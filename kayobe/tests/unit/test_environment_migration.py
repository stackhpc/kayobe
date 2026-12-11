# Copyright (c) 2026 StackHPC Ltd.
#
# Licensed under the Apache License, Version 2.0 (the "License"); you may
# not use this file except in compliance with the License. You may obtain
# a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
# WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
# License for the specific language governing permissions and limitations
# under the License.

import os
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import yaml

from kayobe import environment_migration
from kayobe import exception
from kayobe import utils


BASELINE_FILES = {
    "monitoring.yml": (
        "---\n"
        "# Threshold for the low memory alert, in GiB.\n"
        "#low_memory_gib:\n"
        "\n"
        "# Whether to warn about bonds with a single link.\n"
        "warn_bond: true\n"),
    "kolla/globals.yml": (
        "---\n"
        "# Templated: not valid YAML as a whole.\n"
        "kolla_base: true\n"
        "{{ lookup('template', 'extra.j2') }}\n"),
    "kolla/config/nova.conf": (
        "[libvirt]\n"
        "hw_machine_type = x86_64=q35\n"),
    "inventory/group_vars/all/lvm": (
        "---\n"
        "lvm_groups: []\n"),
    "environments/mixin/inspector.yml": (
        "---\n"
        "inspector_add_ports: all\n"),
    "inventory/groups": (
        "# Groups of hosts.\n"
        "[controllers]\n"
        "\n"
        "[compute]\n"
        "\n"
        "[overcloud:children]\n"
        "controllers\n"
        "compute\n"
        "\n"
        "[compute:vars]\n"
        "numa=false\n"
        "\n"
        "[seed]\n"
        "seed01 ansible_host=10.0.0.5\n"),
}


class GitConfig(object):
    """A Kayobe configuration in a temporary git repository."""

    def __init__(self, path, subdir=("etc", "kayobe")):
        self.root = path
        self.config_path = os.path.join(path, *subdir)
        self.git("init", "-q")

    def git(self, *args):
        return subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example",
             "-c", "commit.gpgsign=false", *args],
            cwd=self.root, check=True, capture_output=True,
            text=True).stdout

    def path(self, rel):
        return os.path.join(self.config_path, rel)

    def write(self, rel, text):
        os.makedirs(os.path.dirname(self.path(rel)), exist_ok=True)
        with open(self.path(rel), "w") as f:
            f.write(text)

    def read(self, rel):
        with open(self.path(rel)) as f:
            return f.read()

    def replace(self, rel, old, new):
        self.write(rel, self.read(rel).replace(old, new))

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)

    def dependencies(self, env):
        rel = "environments/%s/.kayobe-environment" % env
        return yaml.safe_load(self.read(rel))["dependencies"]


class TestSharedEnvironmentName(unittest.TestCase):

    maxDiff = None

    def test_names(self):
        cases = [
            (["mycloud-dev", "mycloud-staging", "mycloud-production"],
             "mycloud-shared"),
            (["acme-eu-prod", "acme-eu-dev"], "acme-eu-shared"),
            (["mycloud_dev", "mycloud_prod"], "mycloud_shared"),
            (["mycloud-dev", "mycloud-devel"], "mycloud-shared"),
            (["mycloud", "mycloud-dev"], "mycloud-shared"),
            (["prod", "staging"], "site-shared"),
            (["production"], "site-shared"),
            ([], "site-shared"),
        ]
        for environments, expected in cases:
            self.assertEqual(
                expected,
                environment_migration.shared_environment_name(environments),
                environments)


class TestCreateFromBaseline(unittest.TestCase):

    maxDiff = None

    def setUp(self, subdir=("etc", "kayobe")):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.config = GitConfig(self._tmp.name, subdir)
        for rel, text in BASELINE_FILES.items():
            self.config.write(rel, text)
        self.config.commit("Baseline")
        self.config.git("branch", "baseline")
        # Loading the inventory is slow, so assume groups may share hosts,
        # unless a test loads it.
        self.group_hosts = mock.patch.object(
            environment_migration._Migration, "_find_group_hosts",
            autospec=True, return_value=None)
        self.group_hosts.start()
        self.addCleanup(mock.patch.stopall)

    def _migrate(self, environment=None):
        return environment_migration.create_from_baseline(
            self.config.config_path, "baseline",
            shared_environment=environment)

    def _assert_base_matches_baseline(self):
        diff = self.config.git("diff", "baseline", "--", "etc/kayobe",
                               ":(exclude)etc/kayobe/environments")
        self.assertEqual("", diff)

    def _add_site_environments(self):
        self.config.write("environments/mycloud-dev/inventory/hosts",
                          "[controllers]\ndev-ctl01\n")
        self.config.write("environments/mycloud-prod/.kayobe-environment",
                          "---\ndependencies:\n  - mixin\n")
        self.config.write("environments/mycloud-prod/inventory/hosts",
                          "[controllers]\nprod-ctl01\n")

    def _use_common(self):
        """Make mycloud-common the lowest dependency of both environments."""
        self.config.write("environments/mycloud-dev/.kayobe-environment",
                          "---\ndependencies:\n  - mycloud-common\n")
        self.config.write("environments/mycloud-prod/.kayobe-environment",
                          "---\ndependencies:\n  - mycloud-common\n"
                          "  - mixin\n")

    def test_multiple_environments(self):
        self._add_site_environments()
        self.config.replace("monitoring.yml", "#low_memory_gib:\n",
                            "low_memory_gib: 8\n")
        self.config.replace("kolla/config/nova.conf",
                            "hw_machine_type = x86_64=q35\n",
                            "hw_machine_type = x86_64=q35\n"
                            "# Site: pass the host CPU through.\n"
                            "cpu_mode = host-passthrough\n")
        self.config.write("kolla/globals.yml",
                          self.config.read("kolla/globals.yml") +
                          "\n# Site: external TLS.\n"
                          "kolla_enable_tls_external: true\n")
        self.config.write("inventory/group_vars/all/lvm",
                          "---\n# Site: bigger volumes.\n"
                          "lvm_groups: [data]\n")
        self.config.commit("Site configuration")

        report = self._migrate()

        self.assertEqual("mycloud-shared", report.target_environment)
        self.assertEqual([], report.manual)
        self._assert_base_matches_baseline()
        self.assertEqual(
            "---\n"
            "# Moved from etc/kayobe/monitoring.yml\n"
            "# Threshold for the low memory alert, in GiB.\n"
            "low_memory_gib: 8\n",
            self.config.read("environments/mycloud-shared/monitoring.yml"))
        self.assertEqual(
            "# Moved from etc/kayobe/kolla/config/nova.conf\n"
            "[libvirt]\n"
            "# Site: pass the host CPU through.\n"
            "cpu_mode = host-passthrough\n",
            self.config.read(
                "environments/mycloud-shared/kolla/config/nova.conf"))
        self.assertEqual(
            "---\n"
            "# Moved from etc/kayobe/kolla/globals.yml\n"
            "# Site: external TLS.\n"
            "kolla_enable_tls_external: true\n",
            self.config.read("environments/mycloud-shared/kolla/globals.yml"))
        self.assertEqual(
            "---\n"
            "# Moved from etc/kayobe/inventory/group_vars/all/lvm\n"
            "# Site: bigger volumes.\n"
            "lvm_groups: [data]\n",
            self.config.read(
                "environments/mycloud-shared/inventory/group_vars/all/lvm"))
        # An inventory directory with only group_vars cannot be loaded.
        self.assertTrue(os.path.isfile(self.config.path(
            "environments/mycloud-shared/inventory/hosts")))
        # The new environment has the lowest precedence of the
        # dependencies, as the base configuration did.
        self.assertEqual(["mycloud-shared"],
                         self.config.dependencies("mycloud-dev"))
        self.assertEqual(["mycloud-shared", "mixin"],
                         self.config.dependencies("mycloud-prod"))

    def test_explicit_environment_name(self):
        self._add_site_environments()
        self.config.replace("monitoring.yml", "warn_bond: true",
                            "warn_bond: false")
        self.config.commit("Site configuration")

        report = self._migrate(environment="common")

        self.assertEqual("common", report.target_environment)
        self.assertTrue(os.path.isfile(
            self.config.path("environments/common/monitoring.yml")))
        self.assertEqual(["common"], self.config.dependencies("mycloud-dev"))

    def test_no_environments(self):
        self.config.replace("monitoring.yml", "warn_bond: true",
                            "warn_bond: false")
        self.config.write("network-allocation.yml",
                          "---\ninternal_ips:\n  ctl01: 10.0.0.11\n")
        self.config.commit("Site configuration")

        report = self._migrate()

        self.assertEqual("site-shared", report.target_environment)
        self.assertEqual([], report.manual)
        # With no environments in use, the active environment will be the
        # new one, so it takes a copy of the IP allocation file. The base
        # copy stays for commands run with no environment, which would
        # otherwise allocate the IPs again.
        self.assertEqual(
            self.config.read("network-allocation.yml"),
            self.config.read("environments/site-shared/"
                             "network-allocation.yml"))
        self.assertIn("network-allocation.yml: Kayobe reads this only",
                      " ".join(report.notes))
        self.assertIn("KAYOBE_ENVIRONMENT=site-shared",
                      " ".join(report.notes))

    def test_active_environment_file_with_environments(self):
        self._add_site_environments()
        self.config.write("network-allocation.yml",
                          "---\ninternal_ips:\n  ctl01: 10.0.0.11\n")
        self.config.replace("monitoring.yml", "warn_bond: true",
                            "warn_bond: false")
        self.config.commit("Site configuration")

        report = self._migrate()

        # The base copy is unused while an environment is active, so moving
        # it would bring it back into use.
        self.assertEqual(1, len(report.manual))
        self.assertIn("network-allocation.yml", report.manual[0])
        self.assertTrue(os.path.isfile(
            self.config.path("network-allocation.yml")))
        self.assertFalse(os.path.exists(self.config.path(
            "environments/mycloud-shared/network-allocation.yml")))

    def test_removed_variable(self):
        self._add_site_environments()
        site_text = "---\n# Removed warn_bond.\n"
        self.config.write("monitoring.yml", site_text)
        self.config.commit("Site configuration")

        report = self._migrate()

        self.assertEqual(1, len(report.manual))
        self.assertIn("warn_bond", report.manual[0])
        self.assertEqual(site_text, self.config.read("monitoring.yml"))

    def test_formatting_only(self):
        self._add_site_environments()
        self.config.replace("monitoring.yml", "# Whether to warn",
                            "# Site comment.\n# Whether to warn")
        self.config.replace("kolla/config/nova.conf", "[libvirt]\n",
                            "# Site comment.\n[libvirt]\n")
        self.config.commit("Site configuration")

        report = self._migrate()

        self._assert_base_matches_baseline()
        self.assertEqual(3, len(report.notes))
        self.assertIn("only comments or formatting", report.notes[0])
        self.assertIn("only comments or formatting", report.notes[1])
        self.assertIn("Nothing to move", report.notes[2])
        # Nothing moved, so the environment is not created and nothing
        # depends on it.
        self.assertFalse(os.path.exists(self.config.path(
            "environments/mycloud-shared")))
        self.assertFalse(os.path.exists(self.config.path(
            "environments/mycloud-dev/.kayobe-environment")))

    def test_inventory(self):
        self._add_site_environments()
        self.config.write("inventory/groups", (
            "# Groups of hosts.\n"
            "[controllers]\n"
            "\n"
            "[compute]\n"
            "\n"
            "[overcloud:children]\n"
            "controllers\n"
            "compute\n"
            "\n"
            "[compute:vars]\n"
            "numa=true\n"
            "# Site: huge pages.\n"
            "hugepages=1G\n"
            "\n"
            "[seed]\n"
            "seed01 ansible_host=10.0.0.5 ansible_user=centos\n"
            "\n"
            "[compute:children]\n"
            "gpu-compute\n"
            "\n"
            "# Site: GPU compute nodes.\n"
            "[gpu-compute]\n"))
        self.config.commit("Site configuration")

        report = self._migrate()

        self.assertEqual([], report.manual)
        self._assert_base_matches_baseline()
        self.assertEqual(
            "# Moved from etc/kayobe/inventory/groups\n"
            "[compute:vars]\n"
            "numa=true\n"
            "# Site: huge pages.\n"
            "hugepages=1G\n"
            "\n"
            "[seed]\n"
            "seed01 ansible_host=10.0.0.5 ansible_user=centos\n"
            "\n"
            "[compute:children]\n"
            "gpu-compute\n"
            "\n"
            "# Site: GPU compute nodes.\n"
            "[gpu-compute]\n",
            self.config.read("environments/mycloud-shared/inventory/groups"))

    def test_inventory_removed_entries(self):
        self._add_site_environments()
        # Removing a child group, and an inline host variable, cannot be
        # done from an environment.
        self.config.replace("inventory/groups", "controllers\ncompute\n",
                            "controllers\n")
        self.config.replace("inventory/groups", "seed01 ansible_host=10.0.0.5",
                            "seed01")
        self.config.commit("Site configuration")

        report = self._migrate()

        self.assertEqual(1, len(report.manual))
        self.assertIn("[overcloud:children] compute", report.manual[0])
        self.assertIn("[seed] seed01", report.manual[0])

    def test_inventory_merge(self):
        self._add_site_environments()
        self.config.write("environments/mycloud-common/inventory/groups",
                          "[compute:vars]\nnuma=auto\n")
        self._use_common()
        self.config.replace("inventory/groups", "numa=false",
                            "numa=true\nhugepages=1G")
        self.config.commit("Site configuration")

        report = self._migrate()

        self.assertEqual("mycloud-common", report.target_environment)
        # numa was already set in the environment, which took precedence.
        self.assertEqual(
            "[compute:vars]\nnuma=auto\n"
            "\n"
            "# Moved from etc/kayobe/inventory/groups\n"
            "[compute:vars]\n"
            "hugepages=1G\n",
            self.config.read("environments/mycloud-common/inventory/groups"))
        self.assertEqual(2, len(report.notes))

    def _hook(self, name):
        return "hooks/overcloud-host-configure/post.d/%s" % name

    def test_run_again(self):
        self._add_site_environments()
        self.config.replace("monitoring.yml", "warn_bond: true",
                            "warn_bond: false")
        self.config.commit("Site configuration")
        self._migrate()
        self.config.commit("Migrate")
        # More changes to the base configuration after the migration.
        self.config.replace("monitoring.yml", "#low_memory_gib:\n",
                            "low_memory_gib: 8\n")
        self.config.replace("kolla/config/nova.conf",
                            "hw_machine_type = x86_64=q35\n",
                            "hw_machine_type = x86_64=q35\n"
                            "cpu_mode = host-passthrough\n")
        self.config.commit("More site configuration")

        report = self._migrate()

        self.assertEqual("mycloud-shared", report.target_environment)
        self.assertEqual([], report.manual)
        self._assert_base_matches_baseline()
        self.assertEqual(
            "---\n"
            "# Moved from etc/kayobe/monitoring.yml\n"
            "# Whether to warn about bonds with a single link.\n"
            "warn_bond: false\n"
            "\n"
            "# Moved from etc/kayobe/monitoring.yml\n"
            "# Threshold for the low memory alert, in GiB.\n"
            "low_memory_gib: 8\n",
            self.config.read("environments/mycloud-shared/monitoring.yml"))
        self.assertTrue(os.path.isfile(self.config.path(
            "environments/mycloud-shared/kolla/config/nova.conf")))
        self.assertEqual(["mycloud-shared", "mixin"],
                         self.config.dependencies("mycloud-prod"))

    def _status(self):
        return self.config.git("status", "--porcelain")

    def test_idempotent(self):
        self._add_site_environments()
        self.config.replace("monitoring.yml", "#low_memory_gib:\n",
                            "low_memory_gib: 8\n")
        self.config.replace("kolla/config/nova.conf",
                            "hw_machine_type = x86_64=q35\n",
                            "hw_machine_type = x86_64=q35\n"
                            "cpu_mode = host-passthrough\n")
        self.config.write("ansible/templates/site.j2", "x\n")
        self.config.write("monitoring.yml", "---\n")
        self.config.commit("Site configuration")
        self._migrate()
        self.config.commit("Migrate")

        report = self._migrate()

        self.assertEqual("", self._status())
        self.assertEqual("mycloud-shared", report.target_environment)
        self.assertEqual([], report.moved)
        # Changes that are not moved are reported every time.
        self.assertEqual(1, len(report.kept))
        self.assertEqual(1, len(report.manual))

    def test_idempotent_nothing_to_move(self):
        self._add_site_environments()
        self.config.commit("Site configuration")

        self._migrate()
        self.assertEqual("", self._status())
        self._migrate()
        self.assertEqual("", self._status())

    def test_find_existing_shared_environment(self):
        self._add_site_environments()
        self.config.write("environments/mycloud-common/monitoring.yml",
                          "---\nwarn_bond: true\n")
        self.config.write("environments/mycloud-dev/.kayobe-environment",
                          "---\ndependencies:\n  - mycloud-common\n")
        self.config.write("environments/mycloud-prod/.kayobe-environment",
                          "---\ndependencies:\n  - mycloud-common\n"
                          "  - mixin\n")
        self.config.replace("monitoring.yml", "#low_memory_gib:\n",
                            "low_memory_gib: 8\n")
        self.config.commit("Site configuration")

        report = self._migrate()

        self.assertEqual("mycloud-common", report.target_environment)
        self.assertFalse(os.path.exists(self.config.path(
            "environments/mycloud-shared")))
        self.assertIn("low_memory_gib: 8",
                      self.config.read(
                          "environments/mycloud-common/monitoring.yml"))

    def test_given_site_environments(self):
        self._add_site_environments()
        self.config.write("environments/other/inventory/hosts",
                          "[controllers]\nother-ctl01\n")
        self.config.replace("monitoring.yml", "warn_bond: true",
                            "warn_bond: false")
        self.config.commit("Site configuration")

        report = environment_migration.create_from_baseline(
            self.config.config_path, "baseline",
            site_environments=["mycloud-dev", "mycloud-prod"])

        self.assertEqual("mycloud-shared", report.target_environment)
        self.assertEqual([], report.manual)
        self.assertEqual(["mycloud-shared"],
                         self.config.dependencies("mycloud-dev"))
        self.assertFalse(os.path.exists(self.config.path(
            "environments/other/.kayobe-environment")))
        self.assertIn("other: site environments not given", report.notes[0])
        self.assertIn("\nNotes (2)\n", report.text())
        self.assertIn("\n  other: site environments not given",
                      report.text())
        # A second run finds the shared environment they depend on.
        self.config.git("add", "-A", "-f", ".")
        self.config.commit("Migrated")
        report = environment_migration.create_from_baseline(
            self.config.config_path, "baseline",
            site_environments=["mycloud-dev", "mycloud-prod"])
        self.assertEqual("mycloud-shared", report.target_environment)
        self.assertEqual([], report.moved)
        self.assertEqual([], report.manual)
        # A name that is not a site environment is refused.
        self.assertRaises(
            exception.Error, environment_migration.create_from_baseline,
            self.config.config_path, "baseline",
            site_environments=["mycloud-dev", "missing"])

    def test_manual_details(self):
        self.config.write("environments/site/inventory/hosts", "[seed]\n")
        self.config.replace("monitoring.yml", "#low_memory_gib:\n",
                            "low_memory_gib: 8\n")
        self.config.replace("inventory/group_vars/all/lvm",
                            "lvm_groups: []\n", "")
        self.config.commit("Site configuration")

        report = self._migrate()

        self.assertEqual(1, len(report.manual))
        self.assertIn("lvm_groups", report.manual[0])
        # The site's change it is about is shown below it.
        self.assertIn("-lvm_groups: []", report.details[0])
        self.assertTrue(report.details[0][0].startswith("@@"))
        text = report.text()
        self.assertIn("\nNeeds manual attention (1)\n  etc/kayobe/", text)
        self.assertIn("\n      -lvm_groups: []\n", text)
        self.assertTrue(text.endswith(
            "\n2 moved, 0 kept, 1 needs manual attention\n"), text)
        self.assertNotIn("\033[", text)
        # Coloured for a terminal.
        text = report.text(color=True)
        self.assertIn("\033[31m-lvm_groups: []\033[0m", text)
        self.assertIn("\033[1;33mNeeds manual attention (1)\033[0m", text)
        self.assertIn("  \033[1metc/kayobe/inventory/group_vars/all/lvm"
                      "\033[0m: ", text)

    def test_manual_details_only_relevant_hunks(self):
        lines = ["var_%s: %d\n" % (k, i) for i, k in enumerate("abcdefghij")]
        self.config.write("vars.yml", "---\n" + "".join(lines))
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.replace("vars.yml", "var_a: 0\n", "var_a: 10\n")
        self.config.replace("vars.yml", "var_j: 9\n", "")
        self.config.write("environments/site/inventory/hosts", "[seed]\n")
        self.config.commit("Site configuration")

        report = self._migrate()

        self.assertEqual(1, len(report.manual))
        details = "\n".join(report.details[0])
        self.assertIn("-var_j: 9", details)
        self.assertNotIn("var_a: 10", details)

    def test_site_commented_out_variable_moves(self):
        self.config.write("seed.yml", "---\n# A list of zones.\n"
                          "#seed_firewalld_zones:\n\n# Login.\n"
                          "#seed_login:\n")
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.write("environments/site/inventory/hosts", "[seed]\n")
        self.config.write("seed.yml", "---\n# A list of zones.\n"
                          "#seed_firewalld_zones: \"{{ zones }}\"\n"
                          "seed_firewalld_zones:\n  - internal: true\n\n"
                          "# Login.\n#seed_login:\nseed_login: true\n")
        self.config.commit("Site configuration")

        report = self._migrate()

        # The site's commented-out alternative moves with the variable, but
        # not the base file's placeholder.
        self.assertEqual([], report.manual)
        self.assertEqual(
            "---\n# Moved from etc/kayobe/seed.yml\n# A list of zones.\n"
            "#seed_firewalld_zones: \"{{ zones }}\"\n"
            "seed_firewalld_zones:\n  - internal: true\n\n"
            "# Login.\nseed_login: true\n",
            self.config.read("environments/site-shared/seed.yml"))

    def test_other_added_file_stays(self):
        self.config.write("environments/site/inventory/hosts", "[seed]\n")
        self.config.write("overcloud-introspection-data/controller1.json",
                          "{}\n")
        self.config.commit("Site configuration")

        report = self._migrate()

        # Not in the baseline, so it does not conflict with it.
        self.assertEqual([], report.manual)
        self.assertEqual(1, len(report.kept))
        self.assertIn("controller1.json: added by the site", report.kept[0])
        self.assertEqual("{}\n", self.config.read(
            "overcloud-introspection-data/controller1.json"))

    def test_dummy_variable_ignored(self):
        dummy = "workaround_ansible_issue_8743: yes\n"
        self.config.write("zzz.yml", "---\n" + dummy)
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.write("environments/site/inventory/hosts", "[seed]\n")
        self.config.write("environments/site/globals.yml", "---\n" + dummy)
        self.config.write("dev-tools.yml", "---\nfoo: 1\n" + dummy)
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        # The dummy variable every file sets does not stop the move.
        self.assertEqual([], report.manual)
        self.assertEqual("---\nfoo: 1\n" + dummy, self.config.read(
            "environments/site/dev-tools.yml"))

    def test_site_section_heading_moves(self):
        self.config.write("globals.yml", "---\n# User.\n#user:\n\n"
                          "#####\n# Engine.\n\n#engine: default\n")
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.write("environments/site/inventory/hosts", "[seed]\n")
        self.config.write("globals.yml", "---\n# User.\nuser: heck\n\n"
                          "#####\n# Engine.\n\n#engine: default\n\n"
                          "#####\n# Site local configuration.\n\n"
                          "growroot_group: overcloud\nswap_group: x\n")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        # The site's heading moves with the first variable below it, but not
        # the base file's.
        self.assertEqual([], report.manual)
        self.assertEqual(
            "---\n# Moved from etc/kayobe/globals.yml\n# User.\n"
            "user: heck\n\n#####\n# Site local configuration.\n"
            "growroot_group: overcloud\n\nswap_group: x\n",
            self.config.read("environments/site/globals.yml"))
        # Idempotent: the heading is not added again.
        self.config.git("add", "-A", "-f", ".")
        self.config.commit("Migrated")
        report = self._migrate(environment="site")
        self.assertEqual([], report.moved)
        self.assertEqual([], report.manual)

    def test_group_vars_of_groups_without_shared_hosts(self):
        self.group_hosts.stop()
        self.config.write("inventory/group_vars/compute/x", "---\nfoo: 1\n")
        self.config.write("inventory/group_vars/controllers/y", "---\n")
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.write("environments/site/inventory/hosts",
                          "[controllers]\nctl1\n[compute]\ncmp1\n")
        self.config.write("inventory/group_vars/controllers/y",
                          "---\nfoo: 2\n")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        # No host is in both groups, so no host's value changes.
        self.assertEqual([], report.manual)
        self.assertIn("foo: 2", self.config.read(
            "environments/site/inventory/group_vars/controllers/y"))

        # With a host in both, compute's value would no longer win for it.
        self.config.git("reset", "-q", "--hard")
        self.config.git("clean", "-q", "-f", "-d")
        self.config.write("environments/site/inventory/hosts",
                          "[controllers]\nctl1\n[compute]\nctl1\n")
        self.config.commit("Shared host")

        report = self._migrate(environment="site")

        self.assertEqual(1, len(report.manual))
        self.assertIn("foo (set for group compute", report.manual[0])

    def test_inventory_that_cannot_load(self):
        self.group_hosts.stop()
        self.config.write("environments/site/inventory/hosts",
                          "[controllers\nctl1\n")
        self.config.replace("monitoring.yml", "warn_bond: true",
                            "warn_bond: false")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertIn("The inventory could not be loaded", report.notes[0])

    def test_one_environment(self):
        self.config.write("environments/mycloud/inventory/hosts", "[seed]\n")
        self.config.replace("monitoring.yml", "warn_bond: true",
                            "warn_bond: false")
        self.config.commit("Site configuration")

        report = environment_migration.create_from_baseline(
            self.config.config_path, "baseline",
            site_environments=["mycloud"])

        # It moves into the environment itself.
        self.assertEqual([], report.manual)
        self.assertEqual("mycloud", report.target_environment)
        self.assertIn("warn_bond: false", self.config.read(
            "environments/mycloud/monitoring.yml"))
        self.assertFalse(os.path.exists(self.config.path(
            "environments/site-shared")))

    def test_one_new_environment(self):
        self.config.replace("monitoring.yml", "warn_bond: true",
                            "warn_bond: false")
        self.config.commit("Site configuration")

        report = environment_migration.create_from_baseline(
            self.config.config_path, "baseline",
            site_environments=["mycloud"])

        self.assertEqual([], report.manual)
        self.assertIn("warn_bond: false", self.config.read(
            "environments/mycloud/monitoring.yml"))

    def test_one_environment_mistyped(self):
        self._add_site_environments()
        self.config.replace("monitoring.yml", "warn_bond: true",
                            "warn_bond: false")
        self.config.commit("Site configuration")

        # A name that is not a site environment, while there are some, is
        # likely a typo.
        self.assertRaises(
            exception.Error, environment_migration.create_from_baseline,
            self.config.config_path, "baseline",
            site_environments=["mycloud-prd"])
        self.assertEqual("", self._status())
        # Once added and committed, it is used.
        self.config.write("environments/mycloud-new/.kayobe-environment",
                          "dependencies: []\n")
        self.config.commit("New environment")
        report = environment_migration.create_from_baseline(
            self.config.config_path, "baseline",
            site_environments=["mycloud-new"])
        self.assertEqual("mycloud-new", report.target_environment)
        self.assertEqual([], report.manual)

    def test_shared_environment_is_a_site_environment(self):
        self.assertRaises(
            exception.Error, environment_migration.create_from_baseline,
            self.config.config_path, "baseline", shared_environment="a",
            site_environments=["a", "b"])

    def test_dry_run_rolled_back_on_error(self):
        self.config.write("environments/site/inventory/hosts", "[seed]\n")
        self.config.replace("monitoring.yml", "warn_bond: true",
                            "warn_bond: false")
        self.config.commit("Site configuration")

        with mock.patch.object(environment_migration._Migration,
                               "_add_details", autospec=True,
                               side_effect=KeyboardInterrupt):
            self.assertRaises(
                KeyboardInterrupt, environment_migration.create_from_baseline,
                self.config.config_path, "baseline", dry_run=True)

        self.assertEqual("", self.config.git("status", "--porcelain",
                                             "--ignored"))

    def test_one_environment_with_dependencies(self):
        self.config.write("environments/mycloud/.kayobe-environment",
                          "---\ndependencies:\n  - mixin\n")
        self.config.replace("monitoring.yml", "warn_bond: true",
                            "warn_bond: false")
        self.config.commit("Site configuration")

        # The moved configuration would override mixin's: a shared
        # environment is needed.
        self.assertRaises(
            exception.Error, environment_migration.create_from_baseline,
            self.config.config_path, "baseline",
            site_environments=["mycloud"])
        self.assertEqual("", self._status())

    def test_site_section_heading_in_inventory(self):
        self.config.write("environments/site/inventory/hosts", "[seed]\n")
        seed = "seed01 ansible_host=10.0.0.5\n"
        self.config.replace("inventory/groups", seed,
                            seed + "\n#####\n"
                            "# Site groups.\n\n[gpu]\n\n"
                            "[compute:children]\ngpu\n")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual([], report.manual)
        self.assertIn("#####\n# Site groups.\n[gpu]\n", self.config.read(
            "environments/site/inventory/groups"))

    def test_site_link_to_moved_file(self):
        self.config.write("environments/site/inventory/hosts", "[seed]\n")
        self.config.write("kolla/config/cinder/ceph.conf", "[global]\n")
        os.makedirs(self.config.path("kolla/config/nova"))
        os.symlink("../cinder/ceph.conf",
                   self.config.path("kolla/config/nova/ceph.conf"))
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        # The link is recreated, to the moved file.
        self.assertEqual([], report.manual)
        link = self.config.path("environments/site/kolla/config/nova/"
                                "ceph.conf")
        self.assertEqual("../cinder/ceph.conf", os.readlink(link))
        self.assertEqual("[global]\n", self.config.read(
            "environments/site/kolla/config/nova/ceph.conf"))
        self.assertFalse(os.path.lexists(self.config.path(
            "kolla/config/nova/ceph.conf")))
        self._assert_base_matches_baseline()

    def test_site_link_to_base_file(self):
        self.config.write("environments/site/inventory/hosts", "[seed]\n")
        os.makedirs(self.config.path("kolla/config/nova"))
        os.symlink("../nova.conf",
                   self.config.path("kolla/config/nova/nova-api.conf"))
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        # The base file stays, so the recreated link points back to it.
        self.assertEqual([], report.manual)
        link = self.config.path("environments/site/kolla/config/nova/"
                                "nova-api.conf")
        self.assertEqual("../../../../../kolla/config/nova.conf",
                         os.readlink(link))
        self.assertEqual(self.config.read("kolla/config/nova.conf"),
                         self.config.read("environments/site/kolla/config/"
                                          "nova/nova-api.conf"))
        self._assert_base_matches_baseline()

    def test_templated_ini_outside_blocks(self):
        block = ("{% if kolla_enable_ironic | bool %}\n[DEFAULT]\n"
                 "host = {{ ironic_host }}\n{% endif %}\n")
        self.config.write("kolla/config/nova/nova-compute-ironic.conf", block)
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.write("environments/site/inventory/hosts", "[seed]\n")
        self.config.write("kolla/config/nova/nova-compute-ironic.conf",
                          block + "\n[ironic]\napi_max_retries = 120\n")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        # An option outside the Jinja block moves.
        self.assertEqual([], report.manual)
        self.assertIn("[ironic]\napi_max_retries = 120\n", self.config.read(
            "environments/site/kolla/config/nova/nova-compute-ironic.conf"))
        self._assert_base_matches_baseline()

        # Nor does moving the section header out of the block, as the
        # block's options are the same.
        self.config.git("reset", "-q", "--hard")
        self.config.git("clean", "-q", "-f", "-d")
        self.config.write(
            "kolla/config/nova/nova-compute-ironic.conf",
            "[DEFAULT]\n{% if kolla_enable_ironic | bool %}\n"
            "host = {{ ironic_host }}\n{% endif %}\n"
            "# Builds.\nmax_concurrent_builds = 35\n")
        self.config.commit("Header out of the block")

        report = self._migrate(environment="site")

        self.assertEqual([], report.manual)
        self.assertEqual(
            "[DEFAULT]\n# Builds.\nmax_concurrent_builds = 35\n",
            self.config.read("environments/site/kolla/config/nova/"
                             "nova-compute-ironic.conf").split(
                                 "\n", 1)[1])
        self._assert_base_matches_baseline()

        # An option after the block, in a section it starts, cannot.
        self.config.git("reset", "-q", "--hard", "HEAD~1")
        self.config.git("clean", "-q", "-f", "-d")
        self.config.write("kolla/config/nova/nova-compute-ironic.conf",
                          block + "max_concurrent_builds = 35\n")
        self.config.commit("Option in the block's section")

        report = self._migrate(environment="site")

        self.assertEqual(1, len(report.manual))
        self.assertIn("in a section that a block starts", report.manual[0])

        # A change inside it cannot.
        self.config.git("reset", "-q", "--hard", "HEAD~1")
        self.config.git("clean", "-q", "-f", "-d")
        self.config.replace("kolla/config/nova/nova-compute-ironic.conf",
                            "{{ ironic_host }}", "{{ other_host }}")
        self.config.commit("Inside the block")

        report = self._migrate(environment="site")

        self.assertEqual(1, len(report.manual))
        self.assertIn("changes inside Jinja blocks", report.manual[0])

    def test_dry_run(self):
        self.config.write("environments/site/inventory/hosts", "[seed]\n")
        self.config.replace("monitoring.yml", "#low_memory_gib:\n",
                            "low_memory_gib: 8\n")
        self.config.replace("inventory/group_vars/all/lvm",
                            "lvm_groups: []\n", "")
        self.config.write("site-added.yml", "---\nfoo: 1\n")
        self.config.commit("Site configuration")

        report = environment_migration.create_from_baseline(
            self.config.config_path, "baseline", dry_run=True)

        # Nothing is changed.
        self.assertEqual("", self.config.git("status", "--porcelain",
                                             "--ignored"))
        # The changes it would make are reported, as a diff.
        self.assertEqual(3, len(report.moved))
        self.assertEqual(1, len(report.manual))
        self.assertIn("+low_memory_gib: 8", report.diff)
        self.assertIn("rename to etc/kayobe/environments/site-shared/"
                      "site-added.yml", report.diff)
        self.assertIn("-low_memory_gib: 8", report.diff)
        self.assertNotIn("lvm_groups", report.diff)
        self.assertTrue(report.text().startswith("Dry run, nothing changed"))

    def test_ambiguous_shared_environments(self):
        self._add_site_environments()
        for env in ("common-a", "common-b"):
            self.config.write("environments/%s/vars.yml" % env,
                              "---\nfoo: bar\n")
        self.config.write("environments/mycloud-dev/.kayobe-environment",
                          "---\ndependencies:\n  - common-a\n")
        self.config.write("environments/mycloud-prod/.kayobe-environment",
                          "---\ndependencies:\n  - common-b\n")
        self.config.replace("monitoring.yml", "warn_bond: true",
                            "warn_bond: false")
        self.config.commit("Site configuration")

        self.assertRaises(exception.Error, self._migrate)
        self.assertEqual("", self._status())
        # Naming the environment resolves the ambiguity.
        report = self._migrate(environment="mycloud-shared")
        # mycloud-prod gets it through common-b, so is not changed.
        self.assertEqual(["mycloud-shared"],
                         self.config.dependencies("common-b"))
        self.assertEqual(["common-b"],
                         self.config.dependencies("mycloud-prod"))
        self.assertEqual([], report.manual)

    def test_shared_environment_not_lowest(self):
        self._add_site_environments()
        self.config.write("environments/mycloud-common/vars.yml",
                          "---\nfoo: bar\n")
        self.config.write("environments/mycloud-prod/.kayobe-environment",
                          "---\ndependencies:\n  - mixin\n"
                          "  - mycloud-common\n")
        self.config.replace("monitoring.yml", "warn_bond: true",
                            "warn_bond: false")
        self.config.commit("Site configuration")

        # mycloud-common is shared but cannot take base configuration, so
        # an environment must be named.
        self.assertRaises(exception.Error, self._migrate)

    def test_merge_into_existing_environment(self):
        self._add_site_environments()
        self.config.write("environments/mycloud-common/monitoring.yml",
                          "---\nwarn_bond: true\n")
        self.config.write("environments/mycloud-common/kolla/config/"
                          "nova.conf", "[libvirt]\ncpu_mode = custom\n")
        self._use_common()
        self.config.replace("monitoring.yml", "warn_bond: true",
                            "warn_bond: false")
        self.config.replace("monitoring.yml", "#low_memory_gib:\n",
                            "low_memory_gib: 8\n")
        self.config.replace("kolla/config/nova.conf",
                            "hw_machine_type = x86_64=q35\n",
                            "hw_machine_type = x86_64=q35\n"
                            "cpu_models = foo\n")
        self.config.commit("Site configuration")

        report = self._migrate(environment="mycloud-common")

        self.assertEqual([], report.manual)
        self._assert_base_matches_baseline()
        # Values the environment already set took precedence over the base
        # configuration, so they are kept and the base values dropped.
        self.assertEqual(
            "---\nwarn_bond: true\n"
            "\n"
            "# Moved from etc/kayobe/monitoring.yml\n"
            "# Threshold for the low memory alert, in GiB.\n"
            "low_memory_gib: 8\n",
            self.config.read("environments/mycloud-common/monitoring.yml"))
        self.assertEqual(
            "[libvirt]\ncpu_mode = custom\n"
            "\n"
            "# Moved from etc/kayobe/kolla/config/nova.conf\n"
            "[libvirt]\n"
            "cpu_models = foo\n",
            self.config.read(
                "environments/mycloud-common/kolla/config/nova.conf"))
        self.assertEqual(2, len(report.notes))
        self.assertEqual(["mycloud-common"],
                         self.config.dependencies("mycloud-dev"))
        self.assertEqual(["mycloud-common", "mixin"],
                         self.config.dependencies("mycloud-prod"))

    def test_merge_target_with_dependencies(self):
        self._add_site_environments()
        self.config.write("environments/mycloud-common/.kayobe-environment",
                          "---\ndependencies:\n  - mixin\n")
        self.config.replace("monitoring.yml", "warn_bond: true",
                            "warn_bond: false")
        self.config.commit("Site configuration")

        self.assertRaises(exception.Error, self._migrate,
                          environment="mycloud-common")

    def test_merge_target_not_lowest(self):
        self._add_site_environments()
        self.config.write("environments/mycloud-common/vars.yml",
                          "---\nfoo: bar\n")
        # The mixin has lower precedence than mycloud-common in
        # mycloud-prod: moving base configuration into mycloud-common would
        # let it override the mixin.
        self.config.write("environments/mycloud-prod/.kayobe-environment",
                          "---\ndependencies:\n  - mixin\n"
                          "  - mycloud-common\n")
        self.config.replace("monitoring.yml", "warn_bond: true",
                            "warn_bond: false")
        self.config.commit("Site configuration")

        self.assertRaises(exception.Error, self._migrate,
                          environment="mycloud-common")
        self.assertEqual(
            "", self.config.git("status", "--porcelain",
                                "--untracked-files=no"))

    def test_existing_environment_not_in_git(self):
        self._add_site_environments()
        self.config.replace("monitoring.yml", "warn_bond: true",
                            "warn_bond: false")
        self.config.commit("Site configuration")
        os.makedirs(self.config.path("environments/untracked"))

        self.assertRaises(exception.Error, self._migrate,
                          environment="untracked")

    def test_uncommitted_changes(self):
        self.config.replace("monitoring.yml", "warn_bond: true",
                            "warn_bond: false")

        self.assertRaises(exception.Error, self._migrate)

    def test_changed_vault_value(self):
        self.config.write("secrets.yml", "---\nsecret: !vault |\n  AAAA\n")
        self.config.commit("Baseline secret")
        self.config.git("branch", "-f", "baseline")
        self.config.write("secrets.yml", "---\nsecret: !vault |\n  BBBB\n")
        self.config.commit("Site secret")

        self._migrate(environment="site")

        self.assertEqual("---\n# Moved from etc/kayobe/secrets.yml\n"
                         "secret: !vault |\n  BBBB\n",
                         self.config.read("environments/site/secrets.yml"))

    def test_comment_inside_value(self):
        self.config.replace("monitoring.yml", "#low_memory_gib:\n",
                            "low_memory_gib:\n  - 1\n#  - 2\n  - 3\n")
        self.config.commit("Site configuration")

        self._migrate(environment="site")

        self.assertEqual(
            "---\n# Moved from etc/kayobe/monitoring.yml\n"
            "# Threshold for the low memory alert, in GiB.\n"
            "low_memory_gib:\n  - 1\n#  - 2\n  - 3\n",
            self.config.read("environments/site/monitoring.yml"))

    def test_unseparable_variable(self):
        self.config.replace("monitoring.yml", "#low_memory_gib:\n",
                            '"low_memory_gib": 8\n')
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual(1, len(report.manual))
        self.assertIn("cannot separate variable low_memory_gib",
                      report.manual[0])
        self._assert_unchanged()

    def _assert_unchanged(self):
        self.assertEqual("", self.config.git("status", "--porcelain"))

    def test_variable_in_jinja_block(self):
        self.config.replace("kolla/globals.yml", "kolla_base: true\n",
                            "kolla_base: true\n"
                            "{% if kolla_base_distro == 'rocky' %}\n"
                            "foo: bar\n"
                            "{% endif %}\n")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        # A block the site added around only new variables moves with them.
        self.assertEqual([], report.manual)
        self.assertIn("{% if kolla_base_distro == 'rocky' %}\nfoo: bar\n"
                      "{% endif %}\n", self.config.read(
                          "environments/site/kolla/globals.yml"))
        self._assert_base_matches_baseline()

    def test_variable_in_jinja_if_block_moves_with_it(self):
        self.config.replace("kolla/globals.yml", "kolla_base: true\n",
                            "kolla_base: true\n"
                            "{% if groups['mgrs'] | length > 0 %}\n"
                            "foo: 1\n{% if x %}\nbar: 1\n{% endif %}\n"
                            "{% else %}\nbaz: 1\n{% endif %}\n")
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.replace("kolla/globals.yml", "bar: 1\n",
                            "bar: 2\n# Site.\nqux: 1\n")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        # Moved inside the same conditions: set in the environment when it
        # was set in the site's file.
        self.assertEqual([], report.manual)
        self.assertIn("{% if groups['mgrs'] | length > 0 %}\n{% if x %}\n"
                      "bar: 2\n{% endif %}\n{% endif %}\n", self.config.read(
                          "environments/site/kolla/globals.yml"))
        self.assertIn("# Site.\n{% if groups['mgrs'] | length > 0 %}\n"
                      "{% if x %}\nqux: 1\n{% endif %}\n{% endif %}\n",
                      self.config.read("environments/site/kolla/globals.yml"))
        self._assert_base_matches_baseline()

        # Not after {% else %}.
        self.config.git("reset", "-q", "--hard", "baseline")
        self.config.replace("kolla/globals.yml", "baz: 1", "baz: 2")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual(1, len(report.manual))
        self.assertIn("variable baz is inside a Jinja block other than "
                      "{% if %}, or after {% else %}", report.manual[0])
        self._assert_unchanged()

    def _templated_globals(self, baseline, site):
        self.config.replace("kolla/globals.yml", "kolla_base: true\n",
                            "kolla_base: true\n" + baseline)
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.replace("kolla/globals.yml", baseline, site)
        self.config.commit("Site configuration")
        return self._migrate(environment="site")

    def test_variable_moved_out_of_jinja_block(self):
        report = self._templated_globals(
            "{% if a %}\nfoo: 1\n{% endif %}\n",
            "{% if a %}\n{% endif %}\nfoo: 1\n")

        # Now set unconditionally, so it moves.
        self.assertEqual([], report.manual)
        self.assertIn("\nfoo: 1\n", self.config.read(
            "environments/site/kolla/globals.yml"))
        self._assert_base_matches_baseline()

    def test_variable_moved_into_jinja_block(self):
        report = self._templated_globals(
            "foo: 1\n{% if a %}\n{% endif %}\n",
            "{% if a %}\nfoo: 1\n{% endif %}\n")

        # The base file would still set it unconditionally.
        self.assertEqual(1, len(report.manual))
        self.assertIn("variable foo was moved into a Jinja block",
                      report.manual[0])
        self._assert_unchanged()

    def test_condition_uses_jinja_name(self):
        report = self._templated_globals(
            "{% set use_x = true %}\n{% if use_x %}\nfoo: 1\n{% endif %}\n",
            "{% set use_x = true %}\n{% if use_x %}\nfoo: 2\n{% endif %}\n")

        self.assertEqual(1, len(report.manual))
        self.assertIn("foo uses use_x", report.manual[0])
        self._assert_unchanged()

    def test_jinja_block_closed_and_opened_on_one_line(self):
        report = self._templated_globals(
            "{% if a %}\nx: 1\n{% endif %}{% if b %}\nfoo: 1\n"
            "{% endif %}\n",
            "{% if a %}\nx: 1\n{% endif %}{% if b %}\nfoo: 2\n"
            "{% endif %}\n")

        self.assertEqual(1, len(report.manual))
        self.assertIn("closes a Jinja block and opens another on one line",
                      report.manual[0])
        self._assert_unchanged()

    def test_ini_option_also_in_jinja_block(self):
        self.config.write("kolla/config/nova.conf",
                          "[DEFAULT]\n{% if x %}\ndebug = True\n"
                          "{% endif %}\n")
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.write("kolla/config/nova.conf",
                          "[DEFAULT]\ndebug = False\n{% if x %}\n"
                          "debug = True\n{% endif %}\n")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual(1, len(report.manual))
        self.assertIn("added [DEFAULT] debug, which a Jinja block sets too",
                      report.manual[0])
        self._assert_unchanged()

    def test_site_link_to_partly_moved_file(self):
        self.config.write("environments/site/inventory/hosts", "[seed]\n")
        self.config.write("inventory/group_vars/all/lvm",
                          "---\nlvm_groups: []\nsite_lvm: true\n")
        os.makedirs(self.config.path("inventory/group_vars/compute"))
        os.symlink("../all/lvm",
                   self.config.path("inventory/group_vars/compute/lvm"))
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        # The base file now has the baseline's content.
        self.assertEqual(1, len(report.manual))
        self.assertIn("links to etc/kayobe/inventory/group_vars/all/lvm, "
                      "whose changes moved into", report.manual[0])
        self.assertTrue(os.path.islink(self.config.path(
            "inventory/group_vars/compute/lvm")))

    def test_site_link_to_other_kolla_config_file(self):
        self.config.write("environments/site/inventory/hosts", "[seed]\n")
        self.config.replace("kolla/config/nova.conf", "hw_machine_type",
                            "cpu_mode = host-passthrough\nhw_machine_type")
        os.makedirs(self.config.path("kolla/config/glance"))
        os.symlink("../nova.conf",
                   self.config.path("kolla/config/glance/glance-api.conf"))
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        # Glance would not get the options that moved: only Nova's services
        # merge nova.conf in.
        self.assertEqual(1, len(report.manual))
        self.assertIn("glance-api.conf: links to "
                      "etc/kayobe/kolla/config/nova.conf, whose changes "
                      "moved into", report.manual[0])

    def test_site_link_to_file_appended_to_environment(self):
        self.config.write("environments/site/inventory/hosts", "[seed]\n")
        self.config.write("environments/site/inventory/group_vars/a/vars",
                          "---\nenv_var: 1\n")
        self.config.write("inventory/group_vars/a/vars",
                          "---\nsite_var: 1\n")
        os.makedirs(self.config.path("inventory/group_vars/b"))
        os.symlink("../a/vars",
                   self.config.path("inventory/group_vars/b/vars"))
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        # The linked file stays, so no link is left without a target.
        self.assertIn("etc/kayobe/inventory/group_vars/b/vars links to it",
                      "\n".join(report.manual))
        for path in ("inventory/group_vars/b/vars",
                     "environments/site/inventory/group_vars/b/vars"):
            full = self.config.path(path)
            self.assertFalse(os.path.islink(full) and
                             not os.path.exists(full), path)

    def test_ini_jinja_block_before_sections(self):
        self.config.write("kolla/config/glance.conf",
                          "{% if a %}\nfoo = 1\n{% endif %}\n[DEFAULT]\n")
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.write("kolla/config/glance.conf",
                          "{% if a %}\nfoo = 1\n{% endif %}\n[DEFAULT]\n"
                          "debug = True\n")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual(1, len(report.manual))
        self.assertIn("has an option in a Jinja block before any section",
                      report.manual[0])
        self._assert_unchanged()

    def test_templated_flow_sequence(self):
        report = self._templated_globals("foo: [\n  a,\n]\n",
                                         "foo: [\n  a,\n  b,\n]\n")

        self.assertEqual([], report.manual)
        self.assertIn("foo: [\n  a,\n  b,\n]\n", self.config.read(
            "environments/site/kolla/globals.yml"))
        self._assert_base_matches_baseline()

    def test_site_link_checked_like_other_files(self):
        self.config.write("environments/site/inventory/hosts", "[seed]\n")
        os.symlink("kolla/globals.yml", self.config.path(".site-link"))
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual([], report.manual)
        self.assertIn("not Kayobe configuration", "\n".join(report.kept))
        self.assertTrue(os.path.islink(self.config.path(".site-link")))
        self.assertFalse(os.path.lexists(self.config.path(
            "environments/site/.site-link")))

    def test_nested_key_removed_from_globals(self):
        self.config.replace("kolla/globals.yml", "kolla_base: true\n",
                            "kolla_base: true\nfoo:\n  a: 1\n  b: 2\n")
        self.config.commit("Baseline dict")
        self.config.git("branch", "-f", "baseline")
        self.config.replace("kolla/globals.yml", "  b: 2\n", "")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual(1, len(report.manual))
        self.assertIn("removed foo.b", report.manual[0])
        self._assert_unchanged()

    def test_ini_option_named_like_default(self):
        self.config.write("kolla/config/nova.conf",
                          "[DEFAULT]\ndebug = False\n"
                          "[libvirt]\ndebug = False\n")
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.replace("kolla/config/nova.conf",
                            "[libvirt]\ndebug = False",
                            "[libvirt]\ndebug = True")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        # The change is found, not mistaken for formatting. Kayobe
        # concatenates INI files, so a changed option cannot move.
        self.assertEqual(1, len(report.manual))
        self.assertIn("changed [libvirt] debug", report.manual[0])
        self._assert_unchanged()

    def test_later_base_file_overrides(self):
        self.config.write("zz-site.yml", "---\nwarn_bond: false\n")
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        # monitoring.yml sorts before zz-site.yml, which overrides it.
        self.config.replace("monitoring.yml", "warn_bond: true",
                            "warn_bond: maybe")
        self.config.write("aa-site.yml", "---\nwarn_bond: never\n")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual(2, len(report.manual))
        for message in report.manual:
            self.assertIn("warn_bond (set in etc/kayobe/zz-site.yml)",
                          message)
        self._assert_unchanged()

    def test_merge_target_sets_variable_in_other_file(self):
        self._add_site_environments()
        self._use_common()
        # common.yml sorts before monitoring.yml, but took precedence over
        # the base configuration.
        self.config.write("environments/mycloud-common/common.yml",
                          "---\nwarn_bond: true\n")
        self.config.replace("monitoring.yml", "warn_bond: true",
                            "warn_bond: false")
        self.config.commit("Site configuration")

        report = self._migrate()

        self.assertEqual([], report.manual)
        self.assertFalse(os.path.exists(self.config.path(
            "environments/mycloud-common/monitoring.yml")))
        self.assertEqual(2, len(report.notes))
        self.assertIn("warn_bond is already set", report.notes[0])

    def test_shared_environment_not_used_by_all(self):
        self._add_site_environments()
        self.config.write("environments/mycloud-common/common.yml",
                          "---\nfoo: 1\n")
        self.config.write("environments/mycloud-dev/.kayobe-environment",
                          "---\ndependencies:\n  - mycloud-common\n")
        self.config.replace("monitoring.yml", "warn_bond: true",
                            "warn_bond: false")
        self.config.commit("Site configuration")

        # mycloud-prod would gain mycloud-common's configuration.
        self.assertRaisesRegex(exception.Error, "Cannot tell",
                               self._migrate)
        self.assertRaisesRegex(exception.Error, "mycloud-prod does not "
                               "depend on it", self._migrate,
                               environment="mycloud-common")
        self._assert_unchanged()

    def test_binary_file(self):
        with open(self.config.path("kolla/config/logo.png"), "wb") as f:
            f.write(b"\x89PNG\xff\xfe")
        self.config.commit("Site configuration")

        self._migrate(environment="site")

        with open(self.config.path("environments/site/kolla/config/"
                                   "logo.png"), "rb") as f:
            self.assertEqual(b"\x89PNG\xff\xfe", f.read())

    def test_non_ascii_path(self):
        self.config.write("inventory/host_vars/n\u0153ud1", "---\nfoo: 1\n")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual([], report.manual)
        self.assertTrue(os.path.isfile(self.config.path(
            "environments/site/inventory/host_vars/n\u0153ud1")))

    def test_inventory_script(self):
        self.config.write("inventory/dynamic.py", "import json\n")
        self.config.write("inventory/script", "#!/bin/sh\necho {}\n")
        os.chmod(self.config.path("inventory/script"), 0o755)
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.write("inventory/dynamic.py", "import os\n")
        self.config.write("inventory/script", "#!/bin/sh\necho '{}'\n")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual(2, len(report.manual))
        self._assert_unchanged()

    def test_untracked_files_not_staged(self):
        self._add_site_environments()
        self.config.replace("monitoring.yml", "warn_bond: true",
                            "warn_bond: false")
        self.config.commit("Site configuration")
        self.config.write("environments/mycloud-dev/secret.dec", "secret\n")

        self._migrate()

        self.assertIn("?? etc/kayobe/environments/mycloud-dev/secret.dec",
                      self.config.git("status", "--porcelain"))

    def test_roll_back(self):
        self._add_site_environments()
        self.config.replace("monitoring.yml", "warn_bond: true",
                            "warn_bond: false")
        self.config.replace("kolla/config/nova.conf", "q35", "pc")
        self.config.commit("Site configuration")
        real = environment_migration._Migration._migrate_entries

        def fail(migration, *args):
            real(migration, *args)
            raise RuntimeError("failed")

        with mock.patch.object(environment_migration._Migration,
                               "_migrate_entries", autospec=True,
                               side_effect=fail):
            self.assertRaises(RuntimeError, self._migrate)

        self._assert_unchanged()
        self.assertFalse(os.path.exists(self.config.path(
            "environments/mycloud-shared")))

    def test_variable_changed_in_two_files(self):
        self.config.write("zz-site.yml", "---\nwarn_bond: true\n")
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.replace("monitoring.yml", "warn_bond: true",
                            "warn_bond: a")
        self.config.write("zz-site.yml", "---\nwarn_bond: b\n")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        # b is in effect, and stays so: monitoring.yml is left as it is,
        # and zz-site.yml's value is moved.
        self.assertEqual(1, len(report.manual))
        self.assertIn("monitoring.yml: warn_bond (set in", report.manual[0])
        self.assertIn("warn_bond: b",
                      self.config.read("environments/site/zz-site.yml"))
        self.assertFalse(os.path.exists(
            self.config.path("environments/site/monitoring.yml")))

    def test_comment_blocks_after_variable(self):
        self.config.write("site.yml", "---\nvar1: x\n\n# doc\n#var2:\n\n"
                          "# doc3\n#var3:\n")
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.replace("site.yml", "var1: x", "var1: y")
        self.config.commit("Site configuration")

        self._migrate(environment="site")

        self.assertEqual("---\n# Moved from etc/kayobe/site.yml\nvar1: y\n",
                         self.config.read("environments/site/site.yml"))

    def test_comment_blocks_in_templated_file(self):
        # Uncommenting a variable does not change the one above it.
        self.config.replace("kolla/globals.yml", "kolla_base: true\n",
                            "kolla_base: true\n\n# doc\n#var2:\n")
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.replace("kolla/globals.yml", "#var2:", "var2: 1")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual(["etc/kayobe/kolla/globals.yml -> "
                          "etc/kayobe/environments/site/kolla/globals.yml: "
                          "var2"], report.moved)

    def test_symlink_to_moved_file(self):
        self._add_site_environments()
        self.config.write(self._hook("10-site.yml"), "---\n- hosts: all\n")
        other = "hooks/overcloud-service-deploy/post.d/10-site.yml"
        os.makedirs(os.path.dirname(self.config.path(other)))
        os.symlink("../../overcloud-host-configure/post.d/10-site.yml",
                   self.config.path(other))
        self.config.commit("Site configuration")

        report = self._migrate()

        # Both are left, so that the link still works.
        self.assertEqual(2, len(report.manual))
        self.assertIn("links to it", report.manual[0])
        self.assertIn("symlink to a file in the configuration",
                      report.manual[1])
        self.assertTrue(os.path.exists(self.config.path(other)))

    def test_templated_kolla_config(self):
        self.config.write("kolla/config/keepalived.conf", "[a]\nb = 1\n")
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.replace("kolla/config/keepalived.conf", "b = 1", "b = 2")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        # The most specific keepalived.conf replaces the others, so its
        # options cannot be moved on their own.
        self.assertEqual(1, len(report.manual))
        self._assert_unchanged()

    def test_custom_kolla_config_settings(self):
        self.config.write("kolla.yml", "---\n"
                          "kolla_openstack_custom_config_merge_configs_"
                          "enabled: false\n")
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.replace("kolla/config/nova.conf", "q35", "pc")
        self.config.write("kolla/config/glance.conf", "[a]\nb = 1\n")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual(2, len(report.manual))
        for message in report.manual:
            self.assertIn("kolla_openstack_custom_config_merge_configs_"
                          "enabled", message)
        self._assert_unchanged()

    def test_inventory_host_merged_with_environment(self):
        self._add_site_environments()
        self._use_common()
        self.config.write("environments/mycloud-common/inventory/groups",
                          "[seed]\nseed01 ansible_user=centos\n")
        self.config.replace("inventory/groups", "seed01 ansible_host=10.0.0.5",
                            "seed01 ansible_host=10.0.0.6 ansible_port=22 "
                            "ansible_user=rocky")
        self.config.commit("Site configuration")

        self._migrate()

        # ansible_user was set in the environment, which took precedence.
        # The variables the environment lacks are added to its line for the
        # host, as a host may be listed only once in a group.
        self.assertEqual(
            "[seed]\nseed01 ansible_user=centos ansible_host=10.0.0.6 "
            "ansible_port=22\n",
            self.config.read("environments/mycloud-common/inventory/groups"))
        # A later run can still read the file.
        self.config.commit("Migrate")
        self.config.replace("inventory/groups", "[controllers]\n",
                            "[controllers]\n\n[storage]\n")
        self.config.commit("More site configuration")
        self.assertEqual([], self._migrate().manual)

    def test_inventory_section_comment_and_order(self):
        self.config.write("inventory/hosts",
                          "[controllers]\nctl2\n[compute]  # hypervisors\n")
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.write("inventory/hosts",
                          "[controllers]\nctl2\n[compute]  # hypervisors\n"
                          "comp1\n")
        self.config.commit("Site configuration")

        self._migrate(environment="site")

        self.assertEqual(
            "# Moved from etc/kayobe/inventory/hosts\n[compute]\ncomp1\n",
            self.config.read("environments/site/inventory/hosts"))

        # A host added before a baseline host cannot move: the order of the
        # group would change.
        self.config.commit("Migrate")
        self.config.write("inventory/hosts",
                          "[controllers]\nctl1\nctl2\n[compute]\n")
        self.config.commit("More site configuration")

        report = self._migrate(environment="site")

        self.assertEqual(1, len(report.manual))
        self.assertIn("ctl1 before hosts in the baseline", report.manual[0])

    def test_symlinked_directory(self):
        self._add_site_environments()
        os.makedirs(self.config.path("environments/mycloud-prod/kolla/config"))
        os.symlink("../../../../kolla/config", self.config.path(
            "environments/mycloud-prod/kolla/config/nova"))
        self.config.replace("kolla/config/nova.conf", "q35", "pc")
        self.config.commit("Site configuration")

        report = self._migrate()

        self.assertEqual(1, len(report.manual))
        self.assertIn("links to it", report.manual[0])

    def test_vars_layout(self):
        self._add_site_environments()
        self._use_common()
        self.config.write("inventory/group_vars/compute.yml", "---\nx: 1\n")
        self.config.write("environments/mycloud-common/inventory/group_vars/"
                          "compute/site", "---\ny: 1\n")
        self.config.commit("Site configuration")

        report = self._migrate()

        self.assertEqual(1, len(report.manual))
        self.assertIn("Ansible would not read", report.manual[0])

    def test_roll_back_restores_untracked_file(self):
        self._add_site_environments()
        self.config.replace("monitoring.yml", "warn_bond: true",
                            "warn_bond: false")
        self.config.commit("Site configuration")
        self.config.write("environments/mycloud-dev/.kayobe-environment",
                          "---\ndependencies: []\n")

        with mock.patch.object(environment_migration._Migration,
                               "_add_dependency", autospec=True,
                               side_effect=[None, RuntimeError("failed")]):
            self.assertRaises(RuntimeError, self._migrate)

        self.assertEqual("---\ndependencies: []\n", self.config.read(
            "environments/mycloud-dev/.kayobe-environment"))

    def test_glob_characters_in_path(self):
        self.config.write("kolla/config/foo1.conf", "[a]\nb = 1\n")
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.write("kolla/config/foo[1].conf", "[a]\nb = 2\n")
        self.config.commit("Site configuration")

        self._migrate(environment="site")

        # Only the file named foo[1].conf is moved, not foo1.conf.
        self.assertEqual("D  etc/kayobe/kolla/config/foo[1].conf\n",
                         self.config.git("status", "--porcelain",
                                         "--untracked-files=no", "--",
                                         "etc/kayobe/kolla"))
        self.assertTrue(os.path.isfile(self.config.path(
            "environments/site/kolla/config/foo[1].conf")))

    def test_invalid_environment_name(self):
        for name in ("kayobe", "../x", "a/b", ".hidden"):
            self.assertRaisesRegex(exception.Error, "Invalid environment",
                                   self._migrate, environment=name)

    def test_value_type_change(self):
        self.config.replace("monitoring.yml", "warn_bond: true",
                            "warn_bond: 1")
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.replace("monitoring.yml", "warn_bond: 1",
                            "warn_bond: true")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual(1, len(report.moved))
        self.assertIn("warn_bond", report.moved[0])

    def test_custom_kolla_config_settings_in_group_vars(self):
        self.config.write("inventory/group_vars/all/kolla-custom", "---\n"
                          "kolla_openstack_custom_config_environment_"
                          "merging_enabled: false\n")
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.replace("kolla/config/nova.conf", "q35", "pc")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual(1, len(report.manual))
        self.assertIn("kolla-custom", report.manual[0])

    def test_ini_repeated_option(self):
        self.config.replace("kolla/config/nova.conf", "hw_machine_type",
                            "device_spec = A\ndevice_spec = B\n"
                            "hw_machine_type")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual(1, len(report.manual))
        self.assertIn("repeats [libvirt] device_spec", report.manual[0])
        self._assert_unchanged()

    def test_jinja_inside_variable(self):
        loop = ("{% for host in groups['mgrs'] %}\n"
                "  - \"{{ host }}:9283\"\n{% endfor %}\n")
        self.config.replace("kolla/globals.yml", "kolla_base: true\n",
                            "kolla_base: true\nmgr_endpoints:\n" + loop +
                            "{% if x %}\nconditional: true\n{% endif %}\n")
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.replace("kolla/globals.yml", ":9283", ":9284")
        self.config.replace("kolla/globals.yml", "kolla_base: true\n",
                            "kolla_base: true\n# Site endpoints.\n"
                            "site_endpoints:\n" + loop)
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        # Jinja lines in a variable's value move with it.
        self.assertEqual([], report.manual)
        env = self.config.read("environments/site/kolla/globals.yml")
        self.assertIn("mgr_endpoints:\n" + loop.replace(":9283", ":9284"),
                      env)
        self.assertIn("# Site endpoints.\nsite_endpoints:\n" + loop, env)
        self.assertNotIn("conditional", env)
        self._assert_base_matches_baseline()

    def test_jinja_added_around_variable(self):
        self.config.replace("kolla/globals.yml", "kolla_base: true\n",
                            "{% if x %}\nkolla_base: true\n{% endif %}\n")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual(1, len(report.manual))
        # The base file would still set it unconditionally.
        self.assertIn("variable kolla_base was moved into a Jinja block",
                      report.manual[0])
        self._assert_unchanged()

    def test_jinja_lines_outside_variables_named(self):
        self.config.replace("kolla/globals.yml", "kolla_base: true\n",
                            "kolla_base: true\n{% set y = 1 %}\n")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual(1, len(report.manual))
        self.assertIn("outside the variables, such as Jinja statements: "
                      "+ {% set y = 1 %}", report.manual[0])
        self._assert_unchanged()

    def test_raw_block_added_around_variables(self):
        report = self._templated_globals(
            "foo: \"{{ a }}\"\n",
            "{% raw %}\nfoo: \"{{ a }}\"\nbar: \"{{ b }}\"\n"
            "{% endraw %}\n")

        # Both move inside it: foo's value is now not templated.
        self.assertEqual([], report.manual)
        self.assertIn("{% raw %}\nfoo: \"{{ a }}\"\n{% endraw %}\n",
                      self.config.read("environments/site/kolla/globals.yml"))
        self.assertIn("{% raw %}\nbar: \"{{ b }}\"\n{% endraw %}\n",
                      self.config.read("environments/site/kolla/globals.yml"))
        self._assert_base_matches_baseline()

    def test_condition_changed(self):
        report = self._templated_globals(
            "{% if groups['mgrs'] | length > 0 %}\nfoo: 1\n{% endif %}\n",
            "{% if groups['mgrs'] | default([]) | length > 0 %}\nfoo: 1\n"
            "{% endif %}\n")

        # The base file is still rendered with the baseline's condition.
        self.assertEqual(1, len(report.manual))
        self.assertIn("the site changed the condition of foo from "
                      "{% if groups['mgrs'] | length > 0 %} to "
                      "{% if groups['mgrs'] | default([]) | length > 0 %}, "
                      "but the base file is still rendered with the "
                      "baseline's: make this change in the baseline itself",
                      report.manual[0])
        self._assert_unchanged()

    def test_yaml_inventory(self):
        self.config.write("inventory/hosts",
                          "all:\n  children:\n    compute:\n      hosts:\n"
                          "        comp0:\n")
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.replace("inventory/hosts", "comp0:\n",
                            "comp0:\n        comp1:\n")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual(1, len(report.manual))
        self.assertIn("YAML inventory", report.manual[0])
        self._assert_unchanged()

    def test_symlinked_variables_file(self):
        self._add_site_environments()
        self._use_common()
        self.config.write("environments/mycloud-common/site.yml",
                          "---\nfoo: 1\n")
        self.config.write("../shared/site.yml", "---\nbar: 2\n")
        os.symlink("../shared/site.yml", self.config.path("site.yml"))
        self.config.commit("Site configuration")

        report = self._migrate()

        # The linked file's variables are moved.
        self.assertEqual([], report.manual)
        self.assertIn("bar: 2", self.config.read(
            "environments/mycloud-common/site.yml"))
        self.assertFalse(os.path.lexists(self.config.path("site.yml")))

    def _vault(self, text):
        from ansible.parsing.vault import VaultLib
        from ansible.parsing.vault import VaultSecret
        vault = VaultLib([("default", VaultSecret(b"secret"))])
        return vault.encrypt(text).decode()

    def test_vault_encrypted_file(self):
        self.config.write("zz-secrets.yml",
                          self._vault("---\nwarn_bond: true\n"))
        self.config.replace("monitoring.yml", "warn_bond: true",
                            "warn_bond: false")
        self.config.commit("Site configuration")

        # Without the password, the encrypted file cannot be checked.
        report = self._migrate(environment="site")
        self.assertIn("encrypted with Ansible Vault: give the vault password",
                      report.manual[0])
        self._assert_unchanged()

        # With it, it is found to set warn_bond after monitoring.yml.
        report = environment_migration.create_from_baseline(
            self.config.config_path, "baseline", shared_environment="site",
            vault_password="secret")
        self.assertIn("warn_bond (set in etc/kayobe/zz-secrets.yml)",
                      report.manual[0])
        # The encrypted file the site added is moved as it is.
        self.assertTrue(self.config.read(
            "environments/site/zz-secrets.yml").startswith("$ANSIBLE_VAULT"))

    def test_vault_encrypted_changed_file(self):
        self.config.write("secrets.yml", self._vault("---\na: 1\n"))
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.write("secrets.yml", self._vault("---\na: 2\n"))
        self.config.commit("Site configuration")

        report = environment_migration.create_from_baseline(
            self.config.config_path, "baseline", shared_environment="site",
            vault_password="secret")

        # Moving variables on their own would write them decrypted.
        self.assertEqual(1, len(report.manual))
        self.assertIn("cannot be moved on their own", report.manual[0])
        self._assert_unchanged()

    def test_repository_files_kept(self):
        self.config.write(".gitlab-ci.yml", "---\n")
        self.config.write("README.md", "Site\n")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual(2, len(report.kept))
        self.assertEqual([], report.manual)
        self._assert_unchanged()

    def test_symlink_to_encrypted_file_not_decrypted(self):
        self._add_site_environments()
        self._use_common()
        self.config.write("environments/mycloud-common/secrets.yml",
                          "---\nother: 1\n")
        self.config.write("../secrets/secrets.yml",
                          self._vault("---\npassword: hunter2\n"))
        os.symlink("../secrets/secrets.yml", self.config.path("secrets.yml"))
        self.config.commit("Site configuration")

        report = environment_migration.create_from_baseline(
            self.config.config_path, "baseline", vault_password="secret")

        self.assertEqual(1, len(report.manual))
        self.assertIn("cannot be moved on their own", report.manual[0])
        self.assertNotIn("hunter2", self.config.read(
            "environments/mycloud-common/secrets.yml"))

    def test_wrong_vault_password(self):
        self.config.write("environments/prod/secrets.yml",
                          self._vault("---\na: 1\n"))
        self.config.replace("kolla/config/nova.conf", "hw_machine_type",
                            "cpu_mode = custom\nhw_machine_type")
        self.config.commit("Site configuration")

        report = environment_migration.create_from_baseline(
            self.config.config_path, "baseline", vault_password="wrong")

        # kolla/config settings may be in the file that cannot be read.
        self.assertEqual(1, len(report.manual))
        self.assertIn("could not be decrypted", report.manual[0])

    def test_absolute_symlink(self):
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        with open(os.path.join(outside.name, "prod.yml"), "w") as f:
            f.write("---\na: 1\n")
        self.config.write("environments/prod/inventory/hosts", "[seed]\n")
        os.symlink(os.path.join(outside.name, "prod.yml"),
                   self.config.path("environments/prod/secrets.yml"))
        self.config.replace("monitoring.yml", "warn_bond: true",
                            "warn_bond: false")
        self.config.commit("Site configuration")

        report = self._migrate()

        self.assertEqual([], report.manual)

    def test_encrypted_target_file(self):
        self._add_site_environments()
        self._use_common()
        self.config.write("environments/mycloud-common/monitoring.yml",
                          self._vault("---\nother: 1\n"))
        self.config.replace("monitoring.yml", "#low_memory_gib:",
                            "low_memory_gib: 8")
        self.config.commit("Site configuration")

        report = environment_migration.create_from_baseline(
            self.config.config_path, "baseline", vault_password="secret")

        self.assertEqual(1, len(report.manual))
        self.assertIn("encrypted with Ansible Vault", report.manual[0])
        self.assertTrue(self.config.read(
            "environments/mycloud-common/monitoring.yml").startswith(
                "$ANSIBLE_VAULT"))

    def test_symlinked_target_file(self):
        self._add_site_environments()
        self._use_common()
        os.makedirs(self.config.path("environments/mycloud-common"))
        os.symlink("../mycloud-prod/inventory/hosts", self.config.path(
            "environments/mycloud-common/monitoring.yml"))
        self.config.replace("monitoring.yml", "#low_memory_gib:",
                            "low_memory_gib: 8")
        self.config.commit("Site configuration")

        report = self._migrate()

        self.assertEqual(1, len(report.manual))
        self.assertIn("is a symlink", report.manual[0])
        self._assert_unchanged()

    def test_symlinked_environment_file(self):
        self._add_site_environments()
        os.symlink("../mycloud-prod/.kayobe-environment", self.config.path(
            "environments/mycloud-dev/.kayobe-environment"))
        self.config.commit("Site configuration")

        self.assertRaisesRegex(exception.Error, "is a symlink",
                               self._migrate)

    def test_roll_back_keeps_tracked_symlink(self):
        self._add_site_environments()
        self._use_common()
        self.config.write("environments/mycloud-common/a.yml", "---\n")
        os.symlink("a.yml", self.config.path(
            "environments/mycloud-common/b.yml"))
        self.config.replace("monitoring.yml", "warn_bond: true",
                            "warn_bond: false")
        self.config.commit("Site configuration")

        with mock.patch.object(environment_migration._Migration,
                               "_add_dependency", autospec=True,
                               side_effect=RuntimeError("failed")):
            self.assertRaises(RuntimeError, self._migrate)

        self.assertTrue(os.path.islink(self.config.path(
            "environments/mycloud-common/b.yml")))
        self._assert_unchanged()

    def test_inventory_conflicts_across_files(self):
        self.config.write("inventory/overcloud",
                          "[compute:vars]\nx=2\n[controllers]\nctl2\n")
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        # inventory/overcloud sorts later, and sets x for compute. A host
        # added to controllers comes before ctl2 now, but not once moved,
        # which is accepted.
        self.config.replace("inventory/groups", "numa=false",
                            "numa=false\nx=1")
        self.config.replace("inventory/groups", "[controllers]\n",
                            "[controllers]\nctl1\n")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual(1, len(report.manual))
        self.assertIn("[compute:vars] x, which etc/kayobe/inventory/overcloud",
                      report.manual[0])
        self.assertNotIn("ctl1", report.manual[0])
        self._assert_unchanged()

    def test_inventory_reordered(self):
        self.config.write("inventory/hosts", "[controllers]\nctl1\nctl2\n")
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.write("inventory/hosts", "[controllers]\nctl2\nctl1\n")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual(1, len(report.manual))
        self.assertIn("reordered [controllers]", report.manual[0])
        self._assert_unchanged()

    def test_host_names_with_dots(self):
        self.config.write("inventory/host_vars/ctl.a", "---\nfoo: 1\n")
        self.config.write("inventory/host_vars/ctl.b", "---\nfoo: 1\n")
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.replace("inventory/host_vars/ctl.a", "foo: 1", "foo: 2")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        # ctl.b is another host, which does not override ctl.a.
        self.assertEqual([], report.manual)
        self.assertIn("foo: 2", self.config.read(
            "environments/site/inventory/host_vars/ctl.a"))

    def test_new_site_environment(self):
        self._add_site_environments()
        self._use_common()
        self.config.write("environments/mycloud-common/a.yml", "---\n")
        self.config.write("environments/mycloud-test/inventory/hosts",
                          "[seed]\n")
        self.config.commit("Site configuration")

        self.assertRaisesRegex(exception.Error,
                               "mycloud-test do not depend on mycloud-common",
                               self._migrate)

    def test_invalid_environment_file(self):
        self._add_site_environments()
        self.config.write("environments/mycloud-dev/.kayobe-environment",
                          "---\ndependencies: foo\n")
        self.config.commit("Site configuration")

        self.assertRaisesRegex(exception.Error, "dependencies.* a list",
                               self._migrate)

    def test_ini_value_after_blank_line(self):
        self.config.replace("kolla/config/nova.conf", "hw_machine_type",
                            "foo = a\n\n  b\nhw_machine_type")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual(1, len(report.manual))
        self.assertIn("continues after a blank line", report.manual[0])
        self._assert_unchanged()

    def test_symlink_from_outside_configuration(self):
        self.config.write("inventory/hosts-site", "[seed]\nseed02\n")
        os.makedirs(os.path.join(self.config.root, "tools"))
        os.symlink("../etc/kayobe/inventory/hosts-site",
                   os.path.join(self.config.root, "tools", "site-hosts"))
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual(1, len(report.manual))
        self.assertIn("tools/site-hosts links to it", report.manual[0])

    def test_templated_key_set_twice(self):
        self.config.replace("kolla/globals.yml", "kolla_base: true\n",
                            "kolla_base: true\n{% if a %}\nfoo: 1\n"
                            "{% else %}\nfoo: 2\n{% endif %}\n")
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.replace("kolla/globals.yml", "foo: 1", "foo: 3")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual(1, len(report.manual))
        self.assertIn("sets foo more than once", report.manual[0])
        self._assert_unchanged()

    def test_templated_variable_uses_jinja_name(self):
        self.config.replace("kolla/globals.yml", "kolla_base: true\n",
                            "kolla_base: true\n"
                            "{% set hosts = groups['controllers'] %}\n")
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.replace("kolla/globals.yml", "kolla_base: true\n",
                            "kolla_base: true\n"
                            "foo: \"{{ hosts | join(',') }}\"\n"
                            "bar: 1\n")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual(1, len(report.manual))
        self.assertIn("foo uses hosts", report.manual[0])
        self._assert_unchanged()

    def test_inventory_host_listed_twice(self):
        self.config.write("inventory/hosts",
                          "[compute]\nhost1 a=1\nhost1 b=2\n")
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.replace("inventory/hosts", "a=1", "a=5")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual(1, len(report.manual))
        self.assertIn("lists [compute] host1 more than once",
                      report.manual[0])
        self._assert_unchanged()

    def test_shadowed_group_vars_file(self):
        self.config.write("inventory/group_vars/compute.yml",
                          "---\nfoo: 1\n")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        # With only compute.yml, it moves.
        self.assertEqual(0, len(report.manual))
        self.config.git("reset", "-q", "--hard")
        self.config.write("inventory/group_vars/compute/x", "---\nbar: 1\n")
        self.config.commit("More site configuration")

        report = self._migrate(environment="site2")

        # With compute/ too, Ansible reads only compute/, so neither moves.
        self.assertEqual(2, len(report.manual))
        for message in report.manual:
            self.assertIn("Ansible reads only the first", message)

    def test_dependency_through_another(self):
        self._add_site_environments()
        self.config.write("environments/mycloud-shared/a.yml", "---\n")
        self.config.write("environments/mycloud-dev/.kayobe-environment",
                          "# Dev.\ndependencies:\n  - mycloud-shared\n")
        self.config.write("environments/mycloud-prod/.kayobe-environment",
                          "---\ndependencies:\n  - mycloud-dev\n")
        self.config.commit("Site configuration")
        self.config.replace("monitoring.yml", "warn_bond: true",
                            "warn_bond: false")
        self.config.commit("More site configuration")

        report = self._migrate(environment="mycloud-shared")

        # mycloud-prod has mycloud-shared first through mycloud-dev.
        self.assertEqual([], [m for m in report.moved
                              if "added dependency" in m])
        self.assertEqual("# Dev.\ndependencies:\n  - mycloud-shared\n",
                         self.config.read(
                             "environments/mycloud-dev/.kayobe-environment"))

    def test_dependency_keeps_comments(self):
        self._add_site_environments()
        self.config.write("environments/mycloud-dev/.kayobe-environment",
                          "---\n# Site.\ndependencies:\n  - mixin\n")
        self.config.replace("monitoring.yml", "warn_bond: true",
                            "warn_bond: false")
        self.config.commit("Site configuration")

        self._migrate()

        self.assertEqual(
            "---\n# Site.\ndependencies:\n  - mycloud-shared\n  - mixin\n",
            self.config.read("environments/mycloud-dev/.kayobe-environment"))

    def test_staged_symlink_outside_configuration(self):
        os.makedirs(os.path.join(self.config.root, "tools"))
        os.symlink("../etc/kayobe/monitoring.yml",
                   os.path.join(self.config.root, "tools", "m.yml"))
        self.config.git("add", "tools/m.yml")
        self.config.replace("monitoring.yml", "warn_bond: true",
                            "warn_bond: false")
        self.config.git("commit", "-q", "-m", "Site", "--",
                        "etc/kayobe/monitoring.yml")

        report = self._migrate(environment="site")

        self.assertEqual([], report.manual)

    def test_ini_option_set_in_environment_too(self):
        self._add_site_environments()
        self._use_common()
        self.config.write("environments/mycloud-common/kolla/config/"
                          "nova.conf", "[pci]\nalias = B\n")
        self.config.replace("kolla/config/nova.conf", "[libvirt]",
                            "[pci]\nalias = A\n[libvirt]")
        self.config.commit("Site configuration")

        report = self._migrate()

        # Kayobe concatenates the files, so nova gets both aliases now.
        self.assertEqual(1, len(report.manual))
        self.assertIn("[pci] alias is set in", report.manual[0])
        self._assert_unchanged()

    def test_group_vars_of_another_group(self):
        self.config.write("inventory/group_vars/compute/x", "---\nfoo: 1\n")
        self.config.write("inventory/group_vars/overcloud/y", "---\n")
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.write("inventory/group_vars/overcloud/y",
                          "---\nfoo: 2\nbar: 3\n")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        # compute is deeper, so compute hosts get 1 now. From a later
        # inventory source, overcloud's value would win.
        self.assertEqual(1, len(report.manual))
        self.assertIn("foo (set for group compute", report.manual[0])
        self._assert_unchanged()

    def test_host_variable_in_another_inventory_file(self):
        self.config.write("inventory/a", "[compute]\nhost1 foo=1\n")
        self.config.write("inventory/b", "[controllers]\nhost1 foo=3\n")
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.replace("inventory/a", "foo=1", "foo=2")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual(1, len(report.manual))
        self.assertIn("[compute] host1, which etc/kayobe/inventory/b",
                      report.manual[0])
        self._assert_unchanged()

    def test_symlinked_group_vars_directory(self):
        self.config.write("shared/compute_vars/main.yml", "---\nfoo: 1\n")
        os.makedirs(self.config.path("inventory/group_vars"), exist_ok=True)
        os.symlink("../../shared/compute_vars",
                   self.config.path("inventory/group_vars/compute"))
        self.config.write("inventory/group_vars/controllers", "---\n")
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.write("inventory/group_vars/controllers",
                          "---\nfoo: 2\n")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual(1, len(report.manual))
        # Read through the link, compute's foo is found.
        self.assertIn("foo (set for group compute in "
                      "etc/kayobe/inventory/group_vars/compute/main.yml",
                      report.manual[0])
        self._assert_unchanged()

    def test_inventory_conflicts_symlink_and_script(self):
        self.config.write("hosts-extra", "[compute]\ny a=1\n")
        os.symlink("../hosts-extra", self.config.path("inventory/zz-extra"))
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        # Read through the link, zz-extra sets a for y too.
        self.config.replace("inventory/groups", "[compute]\n",
                            "[compute]\ny a=2\n")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual(1, len(report.manual))
        self.assertIn("[compute] y, which etc/kayobe/inventory/zz-extra",
                      report.manual[0])

        self.config.git("reset", "-q", "--hard")
        self.config.write("inventory/script", "#!/bin/sh\necho {}\n")
        os.chmod(self.config.path("inventory/script"), 0o755)
        self.config.commit("Inventory script")

        report = self._migrate(environment="site")

        self.assertIn("inventory script etc/kayobe/inventory/script",
                      "\n".join(report.manual))

    def test_symlinked_site_environment(self):
        os.makedirs(os.path.join(self.config.root, "prod-env", "inventory"))
        with open(os.path.join(self.config.root, "prod-env", "inventory",
                               "hosts"), "w") as f:
            f.write("[seed]\n")
        os.makedirs(self.config.path("environments"), exist_ok=True)
        os.symlink("../../../prod-env",
                   self.config.path("environments/prod"))
        self.config.replace("monitoring.yml", "warn_bond: true",
                            "warn_bond: false")
        self.config.commit("Site configuration")

        self.assertRaisesRegex(exception.Error, "prod are symlinks",
                               self._migrate)
        self._assert_unchanged()

    def test_host_order_with_target_file(self):
        self._add_site_environments()
        self._use_common()
        self.config.write("environments/mycloud-common/inventory/groups",
                          "[compute]\ncompute1\n")
        self.config.replace("inventory/groups", "[compute]\n",
                            "[compute]\ncompute0\n")
        self.config.commit("Site configuration")

        report = self._migrate()

        # compute0 comes before compute1 now, but not once moved, which is
        # accepted.
        self.assertEqual([], report.manual)
        self.assertIn("compute0", self.config.read(
            "environments/mycloud-common/inventory/groups"))

    def test_only_site_environment_reused(self):
        self.config.replace("monitoring.yml", "warn_bond: true",
                            "warn_bond: false")
        self.config.commit("Site configuration")
        self._migrate(environment="common")
        self.config.commit("Migrate")
        self.config.replace("monitoring.yml", "#low_memory_gib:",
                            "low_memory_gib: 8")
        self.config.commit("More site configuration")

        report = self._migrate()

        self.assertEqual("common", report.target_environment)
        self.assertFalse(os.path.exists(
            self.config.path("environments/site-shared")))

    def test_site_comments_not_moved(self):
        self.config.replace("monitoring.yml", "warn_bond: true\n",
                            "warn_bond: false\n\n# Site: see ticket 42.\n")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        # Dropped, as comments do not change the configuration. The
        # variable still moves.
        self.assertEqual([], report.manual)
        self.assertEqual(1, len(report.moved))
        self.assertIn("warn_bond", report.moved[0])
        self.assertIn("were dropped: # Site: see ticket 42.",
                      "\n".join(report.notes))

    def test_comment_of_variable_the_environment_sets(self):
        self.config.write("environments/site/monitoring.yml",
                          "---\nwarn_bond: true\n")
        self.config.replace("monitoring.yml", "warn_bond: true\n",
                            "#warn_bond: \"{{ x }}\"\nwarn_bond: false\n")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        # The environment's value already won, so the variable and its
        # comment are dropped.
        self.assertEqual([], report.manual)
        self.assertIn('were dropped: #warn_bond: "{{ x }}"',
                      "\n".join(report.notes))
        self.assertEqual("---\nwarn_bond: true\n", self.config.read(
            "environments/site/monitoring.yml"))

    def test_quoted_path_in_scope(self):
        self.config.write("zon\u00e9.yml", "---\nwarn_bond: true\n")
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.replace("monitoring.yml", "warn_bond: true",
                            "warn_bond: false")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual(1, len(report.manual))
        self.assertIn("zon\u00e9.yml", report.manual[0])

    def test_active_environment_file_with_only_site_environment(self):
        self.config.write("environments/prod/kolla/certificates/other.pem",
                          "x\n")
        self.config.write("kolla/certificates/haproxy.pem", "y\n")
        self.config.replace("monitoring.yml", "warn_bond: true",
                            "warn_bond: false")
        self.config.commit("Site configuration")

        report = self._migrate()

        # prod never read the base copy, so it does not gain it.
        self.assertEqual("site-shared", report.target_environment)
        self.assertEqual(1, len(report.manual))
        self.assertIn("haproxy.pem", report.manual[0])
        self.assertFalse(os.path.exists(self.config.path(
            "environments/prod/kolla/certificates/haproxy.pem")))

    def test_extra_kolla_config_rules(self):
        # As in stackhpc-kayobe-config.
        self.config.write("kolla.yml", "---\n"
                          "kolla_openstack_custom_config_rules_extra:\n"
                          "  - glob: \"**/*.example\"\n"
                          "    strategy: noop\n"
                          "    priority: 1\n"
                          "  - glob: \"glance/*.conf\"\n"
                          "    strategy: template\n"
                          "    priority: 10\n")
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.replace("kolla/config/nova.conf", "hw_machine_type",
                            "cpu_mode = custom\nhw_machine_type")
        self.config.write("kolla/config/glance/glance-api.conf",
                          "[a]\nb = 1\n")
        self.config.commit("Baseline glance")
        self.config.git("branch", "-f", "baseline")
        self.config.replace("kolla/config/glance/glance-api.conf", "b = 1",
                            "b = 1\nc = 2")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        # nova.conf is merged as by default, glance-api.conf is not.
        self.assertEqual(1, len(report.manual))
        self.assertIn("the rule for glance/*.conf", report.manual[0])

    def test_kolla_config_default_settings(self):
        self.config.write("kolla.yml", "---\n"
                          "kolla_openstack_custom_config_merge_configs_"
                          "enabled: true\n")
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.replace("kolla/config/nova.conf", "hw_machine_type",
                            "cpu_mode = custom\nhw_machine_type")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual([], report.manual)

    def test_listed_dependency_moved_first(self):
        self._add_site_environments()
        self.config.write("environments/mycloud-common/a.yml", "---\n")
        self.config.write("environments/mycloud-prod/.kayobe-environment",
                          "---\ndependencies:\n  - mycloud-common\n"
                          "  - mycloud-shared\n")
        self.config.replace("monitoring.yml", "warn_bond: true",
                            "warn_bond: false")
        self.config.commit("Site configuration")

        self._migrate(environment="mycloud-shared")

        # mycloud-shared comes below mycloud-common, as the base
        # configuration did.
        ordered = utils.EnvironmentFinder(self.config.config_path,
                                          "mycloud-prod").ordered()
        self.assertEqual(["mycloud-shared", "mycloud-common", "mycloud-prod"],
                         ordered)

    def test_ini_header_with_comment(self):
        self.config.write("kolla/config/nova.conf",
                          "[DEFAULT]\ndebug = true\n[libvirt] # tuning\n"
                          "debug = x\n")
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.replace("kolla/config/nova.conf", "debug = x",
                            "debug = x\n# Site.\ncpu_mode = custom")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual([], report.manual)
        self.assertIn("# Site.\ncpu_mode = custom", self.config.read(
            "environments/site/kolla/config/nova.conf"))

    def test_host_in_two_groups_of_file(self):
        self.config.write("inventory/hosts",
                          "[controllers]\nctl1 ansible_host=10.0.0.1\n"
                          "[network]\nctl1 ansible_host=10.0.0.2\n")
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.replace("inventory/hosts", "10.0.0.1", "10.0.0.3")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual(1, len(report.manual))
        self.assertIn("another group in the file", report.manual[0])
        self._assert_unchanged()

    def test_kolla_config_settings_in_json_and_inventory(self):
        original = self.config.git("rev-parse", "baseline").strip()
        for rel, text in (
                ("kolla.json", '{"kolla_openstack_custom_config_merge_'
                               'configs_enabled": false}\n'),
                ("inventory/extra",
                 "[all:vars]\nkolla_openstack_custom_config_ini_merge_"
                 "strategy_default=template\n")):
            self.config.git("reset", "-q", "--hard", original)
            self.config.write(rel, text)
            self.config.commit("Baseline")
            self.config.git("branch", "-f", "baseline")
            self.config.replace("kolla/config/nova.conf", "hw_machine_type",
                                "cpu_mode = custom\nhw_machine_type")
            self.config.commit("Site configuration")

            report = self._migrate(environment="site")

            self.assertEqual(1, len(report.manual), rel)
            self.assertIn(rel, report.manual[0])

    def test_filtered_file_moved_from_working_tree(self):
        # A clean filter, as Git LFS and git-crypt use, so that the blob is
        # not the file's contents.
        self.config.git("config", "filter.upper.clean", "tr a-z A-Z")
        self.config.git("config", "filter.upper.smudge", "cat")
        with open(os.path.join(self.config.root, ".gitattributes"),
                  "w") as f:
            f.write("*.kernel filter=upper\n")
        self.config.commit("Attributes")
        self.config.git("branch", "-f", "baseline")
        self.config.write("kolla/config/ironic/ironic-agent.kernel",
                          "kernel\n")
        self.config.commit("Site configuration")

        self._migrate(environment="site")

        self.assertEqual("kernel\n", self.config.read(
            "environments/site/kolla/config/ironic/ironic-agent.kernel"))

    def test_jinja_block_forms(self):
        original = self.config.git("rev-parse", "baseline").strip()
        for start, end in (("{% set extra %}", "{% endset %}"),
                           ("{% with x = 1 %}", "{% endwith %}"),
                           ("{#", "#}")):
            self.config.git("reset", "-q", "--hard", original)
            self.config.replace("kolla/globals.yml", "kolla_base: true\n",
                                "kolla_base: true\n%s\nfoo: 1\n%s\n" %
                                (start, end))
            self.config.commit("Baseline")
            self.config.git("branch", "-f", "baseline")
            self.config.replace("kolla/globals.yml", "foo: 1", "foo: 2")
            self.config.commit("Site configuration")

            report = self._migrate(environment="site")

            self.assertEqual(1, len(report.manual), start)
            self.assertIn("inside a Jinja block", report.manual[0])
            self._assert_unchanged()

    def test_only_site_environment_not_created_by_migration(self):
        self.config.write("environments/production/inventory/hosts",
                          "[seed]\n")
        self.config.replace("monitoring.yml", "warn_bond: true",
                            "warn_bond: false")
        self.config.commit("Site configuration")

        report = self._migrate()

        # production is a real environment: the changes go below it.
        self.assertEqual("site-shared", report.target_environment)
        self.assertEqual(["site-shared"],
                         self.config.dependencies("production"))

    def test_extra_rule_with_character_class(self):
        self.config.write("kolla.yml", "---\n"
                          "kolla_openstack_custom_config_rules_extra:\n"
                          "  - glob: \"nova/nova-compute-[ab].conf\"\n"
                          "    strategy: template\n"
                          "    priority: 1500\n")
        self.config.write("kolla/config/nova/nova-compute-a.conf",
                          "[a]\nb = 1\n")
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.replace("kolla/config/nova/nova-compute-a.conf", "b = 1",
                            "b = 1\nc = 2")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual(1, len(report.manual))
        self.assertIn("nova-compute-[ab].conf", report.manual[0])

    def test_copied_kolla_config(self):
        self.config.write("kolla/config/horizon/themes/mine/settings.conf",
                          "[a]\nb = 1\n")
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.replace("kolla/config/horizon/themes/mine/settings.conf",
                            "b = 1", "b = 1\nc = 2")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual(1, len(report.manual))
        self._assert_unchanged()

    def test_vars_order_with_subdirectories(self):
        self.config.write("inventory/group_vars/compute/net/a.yml",
                          "---\nx: 1\n")
        self.config.write("inventory/group_vars/compute/net-extra.yml",
                          "---\nx: 2\n")
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.replace("inventory/group_vars/compute/net/a.yml", "x: 1",
                            "x: 3")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        # Ansible reads net/a.yml before net-extra.yml, which wins.
        self.assertEqual(1, len(report.manual))
        self.assertIn("net-extra.yml", report.manual[0])
        self._assert_unchanged()

    def test_symlinked_group_vars_does_not_block_kolla_config(self):
        self.config.write("environments/mixin/inventory/hosts", "")
        os.makedirs(self.config.path("environments/mixin/inventory/"
                                     "group_vars"))
        os.symlink("../../../../inventory/group_vars/all", self.config.path(
            "environments/mixin/inventory/group_vars/all"))
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.replace("kolla/config/nova.conf", "hw_machine_type",
                            "cpu_mode = custom\nhw_machine_type")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual([], report.manual)

    def test_yaml_special_environment_name(self):
        for name in ("2026", "yes", "null"):
            self.assertRaisesRegex(exception.Error, "Invalid environment",
                                   self._migrate, environment=name)

    def test_uncommitted_environment(self):
        self.config.write("environments/prod/.kayobe-environment", "---\n")
        self.config.replace("monitoring.yml", "warn_bond: true",
                            "warn_bond: false")
        self.config.git("add", self.config.path("monitoring.yml"))
        self.config.git("commit", "-qm", "Site configuration")

        self.assertRaisesRegex(exception.Error, "prod are not committed",
                               self._migrate)
        self.assertEqual("", self.config.git("status", "--porcelain",
                                             "--untracked-files=no"))

    def test_second_run_after_copy(self):
        self.config.write("kolla/passwords.yml", "---\nx: y\n")
        self.config.commit("Site configuration")
        self._migrate()
        self.config.commit("Migrate")

        report = self._migrate()

        # The base copy is site-added still, but the environment has one.
        self.assertEqual([], report.moved)
        self.assertEqual(1, len(report.manual))
        self.assertIn("passwords.yml", report.manual[0])

    def test_inline_variables_before_comment(self):
        self.config.write("inventory/hosts", "[controllers]\nctl0\n")
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.replace("inventory/hosts", "ctl0",
                            "ctl0 ipmi_address=1.2.3.4")
        self.config.write("environments/site/inventory/hosts",
                          "[controllers]\nctl0 ansible_host=10.0.0.1"
                          "  # primary\n")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual([], report.manual)
        self.assertEqual("[controllers]\nctl0 ansible_host=10.0.0.1 "
                         "ipmi_address=1.2.3.4  # primary\n",
                         self.config.read("environments/site/inventory/"
                                          "hosts"))

    def test_keep_chomping_block_scalar(self):
        self.config.replace("monitoring.yml", "warn_bond: true",
                            "warn_bond: false\nfoo: |+\n  text\nbar: 1")
        self.config.write("environments/site/monitoring.yml",
                          "---\nother: |+\n  kept\n")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual([], report.manual)
        data = yaml.safe_load(self.config.read(
            "environments/site/monitoring.yml"))
        self.assertEqual({"other": "kept\n", "warn_bond": False,
                          "foo": "text\n", "bar": 1}, data)

    def test_inline_variable_in_other_group_of_environment(self):
        self.config.write("inventory/hosts", "[compute]\nhost1\n")
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.replace("inventory/hosts", "host1", "host1 foo=site")
        self.config.write("environments/site/inventory/hosts",
                          "[storage]\nhost1 foo=env\n")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual(1, len(report.manual))
        self.assertIn("[compute] host1", report.manual[0])
        self._assert_unchanged()

    def test_document_end_marker(self):
        self.config.replace("monitoring.yml", "warn_bond: true",
                            "warn_bond: false")
        self.config.write("environments/site/monitoring.yml",
                          "---\nother: 1\n...\n")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual([], report.manual)
        self.assertEqual({"other": 1, "warn_bond": False}, yaml.safe_load(
            self.config.read("environments/site/monitoring.yml")))

    def test_jinja_whitespace_control_and_split_tags(self):
        original = self.config.git("rev-parse", "baseline").strip()
        for start, end, problem in (
                ("{%+ if x %}", "{%+ endif %}", "inside a Jinja block"),
                ("{% if\n  x %}", "{% endif %}", "split over lines")):
            self.config.git("reset", "-q", "--hard", original)
            self.config.replace("kolla/globals.yml", "kolla_base: true\n",
                                "kolla_base: true\n%s\nfoo: 1\n%s\n" %
                                (start, end))
            self.config.commit("Baseline")
            self.config.git("branch", "-f", "baseline")
            self.config.replace("kolla/globals.yml", "foo: 1", "foo: 2")
            self.config.commit("Site configuration")

            report = self._migrate(environment="site")

            self.assertEqual(1, len(report.manual), start)
            self.assertIn(problem, report.manual[0])
            self._assert_unchanged()

    def test_indented_ini_option(self):
        with open(self.config.path("kolla/config/nova.conf"), "a") as f:
            f.write("[filter]\n  pci_alias = a\n  pci_alias = b\n")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual(1, len(report.manual))
        self.assertIn("indented line", report.manual[0])
        self._assert_unchanged()

    def test_inline_variable_with_quoted_hash(self):
        self.config.write("inventory/hosts", "[compute]\nhost1 a=1\n")
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.replace("inventory/hosts", "a=1",
                            "a=1 pw='a#b' opts=\"x=1 y=2\"")
        self.config.write("environments/site/inventory/hosts",
                          "[compute]\nhost1 a=1\n")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual([], report.manual)
        self.assertEqual("[compute]\nhost1 a=1 pw='a#b' opts=\"x=1 y=2\"\n",
                         self.config.read("environments/site/inventory/"
                                          "hosts"))

    def test_yaml_inventory_elsewhere(self):
        self.config.write("inventory/hosts", "[compute]\nhost1\n")
        self.config.write("inventory/zz", "all:\n  children:\n"
                          "    compute:\n      hosts:\n        host2:\n")
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.replace("inventory/hosts", "host1", "host1\nhost9")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual(1, len(report.manual))
        self.assertIn("a YAML inventory", report.manual[0])
        self._assert_unchanged()

    def test_environment_name_clashes_with_baseline(self):
        self.config.replace("monitoring.yml", "warn_bond: true",
                            "warn_bond: false")
        self.config.write("environments/prod/.kayobe-environment", "---\n")
        self.config.commit("Site configuration")
        site = self.config.git("rev-parse", "HEAD").strip()
        self.config.git("checkout", "-q", "--detach", "baseline")
        self.config.write("environments/prod/.kayobe-environment", "---\n")
        self.config.commit("Upstream prod")
        self.config.git("branch", "-f", "baseline")
        self.config.git("checkout", "-q", site)

        self.assertRaisesRegex(exception.Error, "same names.*prod",
                               self._migrate)

    def test_submodule(self):
        blob = self.config.git("rev-parse", "HEAD").strip()
        self.config.git("update-index", "--add", "--cacheinfo",
                        "160000,%s,%s" % (blob, os.path.relpath(
                            self.config.path("kolla/config/foo"),
                            self.config.root)))
        self.config.git("commit", "-qm", "Site configuration")
        self.config.git("checkout", "-q", "--", ".")

        report = self._migrate(environment="site")

        self.assertEqual(1, len(report.manual))
        self.assertIn("submodule", report.manual[0])

    def test_roll_back_fails(self):
        self.config.replace("monitoring.yml", "warn_bond: true",
                            "warn_bond: false")
        self.config.commit("Site configuration")
        real_git = environment_migration._Migration._git

        def git(migration, *args, **kwargs):
            if args[:1] == ("reset",):
                raise exception.Error("git reset failed: locked")
            return real_git(migration, *args, **kwargs)

        with mock.patch.object(environment_migration._Migration,
                               "_migrate_variables", autospec=True,
                               side_effect=RuntimeError("failed")):
            with mock.patch.object(environment_migration._Migration, "_git",
                                   autospec=True, side_effect=git):
                self.assertRaisesRegex(exception.Error,
                                       "could not be restored",
                                       self._migrate, environment="site")

    def test_nested_inventory_source(self):
        self.config.write("inventory/hosts", "[controllers]\nctl1\n")
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.write("inventory/a/hosts", "[controllers]\nctl0\n")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        # The base inventory has no such file, so it moves whole.
        self.assertEqual([], report.manual)
        self.assertEqual("[controllers]\nctl0\n", self.config.read(
            "environments/site/inventory/a/hosts"))

    def test_kolla_config_settings_inline_and_unreadable(self):
        original = self.config.git("rev-parse", "baseline").strip()
        for text, problem in (
                ("[compute]\nhost1 kolla_openstack_custom_config_ini_"
                 "merge_strategy_default=override\n", "sets"),
                ("[compute]\nhost1 a='b\n", "cannot be read")):
            self.config.git("reset", "-q", "--hard", original)
            self.config.write("inventory/extra", text)
            self.config.commit("Baseline")
            self.config.git("branch", "-f", "baseline")
            self.config.replace("kolla/config/nova.conf", "hw_machine_type",
                                "cpu_mode = custom\nhw_machine_type")
            self.config.commit("Site configuration")

            report = self._migrate(environment="site")

            self.assertEqual(1, len(report.manual), text)
            self.assertIn(problem, report.manual[0])

    def test_symlinked_directory_in_target(self):
        self.config.write("inventory/group_vars/compute", "---\na: 1\n")
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.replace("inventory/group_vars/compute", "a: 1", "a: 2")
        self.config.replace("monitoring.yml", "warn_bond: true",
                            "warn_bond: false")
        # A directory outside the configuration.
        os.makedirs(os.path.join(self.config.root, "shared/group_vars"))
        with open(os.path.join(self.config.root, "shared/group_vars/x"),
                  "w") as f:
            f.write("---\n")
        os.makedirs(self.config.path("environments/site/inventory"))
        os.symlink(os.path.join(self.config.root, "shared/group_vars"),
                   self.config.path("environments/site/inventory/group_vars"))
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        # The rest is still moved.
        self.assertEqual(1, len(report.manual))
        self.assertIn("is a symlink", report.manual[0])
        self.assertIn("warn_bond: false", self.config.read(
            "environments/site/monitoring.yml"))
        self.assertEqual("---\na: 2\n", self.config.read(
            "inventory/group_vars/compute"))

    def test_globals_scalar_became_dict(self):
        self.config.replace("kolla/globals.yml", "kolla_base: true",
                            "kolla_base:\n  bar: 1")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual(1, len(report.manual))
        self.assertIn("became a dict", report.manual[0])
        self._assert_unchanged()

    def test_ignored_path(self):
        with open(os.path.join(self.config.root, ".gitignore"), "w") as f:
            f.write("lib\n")
        self.config.commit("Ignore")
        self.config.git("branch", "-f", "baseline")
        self.config.write("kolla/config/nova/lib/x.conf", "[a]\nb = 1\n")
        self.config.git("add", "-f", self.config.path(
            "kolla/config/nova/lib/x.conf"))
        self.config.git("commit", "-qm", "Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual([], report.manual)
        self.assertIn("environments/site/kolla/config/nova/lib/x.conf",
                      self.config.git("ls-files"))

    def test_rerun_finds_environment_with_moved_files(self):
        self.config.write("kolla/config/foo.cfg", "x\n")
        self.config.commit("Site configuration")
        self._migrate(environment="mycloud")
        self.assertIn("dependencies: []", self.config.read(
            "environments/mycloud/.kayobe-environment"))
        self.config.commit("Migrate")
        self.config.write("kolla/config/bar.cfg", "y\n")
        self.config.commit("More site configuration")

        report = self._migrate()

        self.assertEqual("mycloud", report.target_environment)
        self.assertTrue(os.path.isfile(self.config.path(
            "environments/mycloud/kolla/config/bar.cfg")))

    def test_other_inventory_files_read_as_ansible_does(self):
        original = self.config.git("rev-parse", "baseline").strip()
        for name, text, problem in (
                # Ignored by Ansible.
                ("README.md", "# Inventory\n\n- a: b\n", None),
                # Read by the INI plugin, with nothing in common.
                ("hosts.example", "[seed]\nseed01\n", None),
                ("hosts.yml", "all:\n  hosts:\n    x:\n", "YAML"),
                ("hosts.toml", "[all.hosts]\n", "TOML")):
            self.config.git("reset", "-q", "--hard", original)
            self.config.write("inventory/hosts", "[compute]\nhost1\n")
            self.config.write("inventory/" + name, text)
            self.config.commit("Baseline")
            self.config.git("branch", "-f", "baseline")
            self.config.replace("inventory/hosts", "host1", "host1\nhost2")
            self.config.commit("Site configuration")

            report = self._migrate(environment="site")

            if problem:
                self.assertEqual(1, len(report.manual), name)
                self.assertIn("a %s inventory" % problem, report.manual[0])
            else:
                self.assertEqual([], report.manual, name)

    def test_unused_baseline_environment_with_secrets(self):
        # Like a CI environment, encrypted with a password the site lacks.
        self.config.write("environments/ci/secrets.yml",
                          "$ANSIBLE_VAULT;1.1;AES256\n0000\n")
        self.config.write("environments/ci/kolla.yml", "---\n"
                          "kolla_openstack_custom_config_merge_configs_"
                          "enabled: false\n")
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.replace("kolla/config/nova.conf", "hw_machine_type",
                            "cpu_mode = custom\nhw_machine_type")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual([], report.manual)
        self.assertIn("cpu_mode = custom", self.config.read(
            "environments/site/kolla/config/nova.conf"))

    def test_target_added_by_baseline(self):
        self.config.replace("monitoring.yml", "warn_bond: true",
                            "warn_bond: false")
        self.config.commit("Site configuration")
        site = self.config.git("rev-parse", "HEAD").strip()
        self.config.git("checkout", "-q", "--detach", "baseline")
        self.config.write("environments/site-shared/.kayobe-environment",
                          "---\n")
        self.config.commit("Upstream site-shared")
        self.config.git("branch", "-f", "baseline")
        self.config.git("checkout", "-q", site)

        self.assertRaisesRegex(exception.Error, "site-shared is in the "
                               "baseline", self._migrate)

    def test_inline_variable_with_same_value_elsewhere(self):
        self.config.write("inventory/hosts.example",
                          "localhost ansible_connection=local\n")
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.write("inventory/hosts",
                          "localhost ansible_connection=local\n"
                          "[compute]\nhost1\n")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual([], report.manual)

    def test_ignored_file_in_target(self):
        with open(os.path.join(self.config.root, ".gitignore"), "w") as f:
            f.write("local-hosts\n")
        self.config.write("environments/site/.kayobe-environment", "---\n")
        self.config.replace("monitoring.yml", "warn_bond: true",
                            "warn_bond: false")
        self.config.commit("Site configuration")
        self.config.write("environments/site/inventory/local-hosts",
                          "[compute]\nsecret\n")

        self.assertRaisesRegex(exception.Error, "untracked or ignored",
                               self._migrate, environment="site")

    def test_moved_file_keeps_permissions(self):
        self.config.write("kolla/config/octavia/client.pem", "key\n")
        os.chmod(self.config.path("kolla/config/octavia/client.pem"), 0o600)
        self.config.commit("Site configuration")

        self._migrate(environment="site")

        mode = os.stat(self.config.path(
            "environments/site/kolla/config/octavia/client.pem")).st_mode
        self.assertEqual(0o600, stat.S_IMODE(mode))

    def test_never_writes_baseline_environment(self):
        self.config.write("environments/ci/a.yml", "---\n")
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        self.config.replace("monitoring.yml", "warn_bond: true",
                            "warn_bond: false")
        self.config.commit("Site configuration")
        real = environment_migration._Migration._append_yaml_variables

        def append(migration, target, *args, **kwargs):
            # As if a bug chose a baseline environment's file.
            return real(migration, migration.envs + "/ci/monitoring.yml",
                        *args, **kwargs)

        with mock.patch.object(environment_migration._Migration,
                               "_append_yaml_variables", autospec=True,
                               side_effect=append):
            self.assertRaisesRegex(exception.Error, "Refusing to write",
                                   self._migrate, environment="site")
        self._assert_unchanged()
        self.assertFalse(os.path.exists(self.config.path(
            "environments/ci/monitoring.yml")))

    def test_non_utf8_locale(self):
        self.config.write("environments/site/monitoring.yml",
                          "---\n# Caf\u00e9.\nother: 1\n")
        self.config.replace("monitoring.yml", "warn_bond: true",
                            "warn_bond: false")
        self.config.commit("Site configuration")

        # Python reads the locale's encoding when it starts, so run the
        # migration in a new process with an ASCII locale.
        env = dict(os.environ, LC_ALL="C", PYTHONCOERCECLOCALE="0",
                   PYTHONUTF8="0", PYTHONPATH=os.pathsep.join(sys.path))
        manual = subprocess.run(
            [sys.executable, "-c",
             "import sys\n"
             "from kayobe import environment_migration as m\n"
             "print(m.create_from_baseline(sys.argv[1], 'baseline', "
             "shared_environment='site').manual)",
             self.config.config_path],
            env=env, capture_output=True, text=True, check=True).stdout

        self.assertEqual("[]\n", manual)
        self.assertIn("# Caf\u00e9.", self.config.read(
            "environments/site/monitoring.yml"))

    def test_hooks_and_playbooks_stay(self):
        self.config.write("ansible/site.yml", "---\n- hosts: all\n")
        self.config.write("hooks/overcloud-host-configure/post.d/10-x.yml",
                          "---\n- hosts: all\n")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual([], report.manual)
        self.assertEqual(2, len(report.kept))
        self.assertTrue(os.path.isfile(self.config.path("ansible/site.yml")))
        # Listed by default, but only counted when not verbose.
        self.assertIn("ansible/site.yml", report.text())
        brief = report.text(verbose=False)
        self.assertNotIn("Kept in the base configuration", brief)
        self.assertIn("2 kept (list them with -v)", brief)

    def test_added_inventory_files_move_whole(self):
        self.config.write("inventory/hosts", "[compute]\nc1\n")
        self.config.write("inventory/group_vars/compute/bmc",
                          "---\nredfish_username: a\n")
        self.config.commit("Baseline")
        self.config.git("branch", "-f", "baseline")
        # Groups the site added, which other files also set or add to.
        self.config.write("inventory/gis", "[gis]\ngi001 ipmi_address=x\n"
                          "[compute:children]\ngis\n")
        self.config.write("inventory/group_vars/gis/bmc",
                          "---\nredfish_username: b\n")
        self.config.commit("Site configuration")

        report = self._migrate(environment="site")

        self.assertEqual([], report.manual)
        self.assertTrue(os.path.isfile(self.config.path(
            "environments/site/inventory/gis")))
        self.assertTrue(os.path.isfile(self.config.path(
            "environments/site/inventory/group_vars/gis/bmc")))
        self._assert_base_matches_baseline()


class TestCreateFromBaselineAtRoot(unittest.TestCase):
    """The Kayobe configuration is the root of its git repository."""

    def test_at_root(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        config = GitConfig(tmp.name, subdir=())
        for rel, text in BASELINE_FILES.items():
            config.write(rel, text)
        config.commit("Baseline")
        config.git("branch", "baseline")
        config.write("environments/prod/inventory/hosts", "[seed]\n")
        config.replace("monitoring.yml", "warn_bond: true",
                       "warn_bond: false")
        config.commit("Site configuration")

        report = environment_migration.create_from_baseline(
            config.config_path, "baseline")

        self.assertEqual([], report.manual)
        self.assertEqual("", config.git("diff", "baseline", "--", ".",
                                        ":(exclude)environments"))
        self.assertEqual("---\n# Moved from monitoring.yml\n"
                         "# Whether to warn about bonds with a single link.\n"
                         "warn_bond: false\n",
                         config.read("environments/site-shared/"
                                     "monitoring.yml"))
        self.assertEqual(["site-shared"], config.dependencies("prod"))
