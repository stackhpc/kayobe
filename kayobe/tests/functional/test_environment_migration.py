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
import re
import shutil
import tempfile
import unittest

from kayobe import environment_migration
from kayobe.tests.unit.test_environment_migration import GitConfig


class TestCreateFromBaselineReference(unittest.TestCase):
    """Site changes to Kayobe's own sample configuration.

    data/environment-migration-site.patch makes site changes to etc/kayobe
    of each kind that can be moved into an environment, and of those that
    stay in the base configuration. Add a case to it to cover a new kind.
    data/environment-migration-baseline.patch first adds files the sample
    does not have to the baseline, such as kolla/config files, for the site
    to change.
    """

    maxDiff = None
    DATA = os.path.join(os.path.dirname(__file__), "data")
    BASELINE_PATCH = os.path.join(DATA, "environment-migration-baseline.patch")
    PATCH = os.path.join(DATA, "environment-migration-site.patch")
    SAMPLE = os.path.join(os.path.dirname(__file__), *[os.pardir] * 3,
                          "etc", "kayobe")
    ENVIRONMENTS = ["mycloud-prod", "mycloud-staging"]

    def setUp(self):
        if not os.path.isdir(self.SAMPLE):
            self.skipTest("Kayobe's sample configuration is not available")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = GitConfig(tmp.name)
        shutil.copytree(self.SAMPLE, self.config.config_path, symlinks=True)
        self.config.git("add", "-A")
        self.config.git("apply", "--index", self.BASELINE_PATCH)
        self.config.commit("Baseline")
        self.config.git("branch", "baseline")
        self.config.git("apply", "--index", self.PATCH)
        self.config.commit("Site configuration")

    def _migrate(self):
        return environment_migration.create_from_baseline(
            self.config.config_path, "baseline",
            site_environments=self.ENVIRONMENTS)

    @staticmethod
    def _paths(messages):
        return sorted(re.split(r": | -> ", m, maxsplit=1)[0]
                      for m in messages)

    def test_reference(self):
        report = self._migrate()

        self.assertEqual([], report.manual)
        self.assertEqual("mycloud-shared", report.target_environment)
        base = "etc/kayobe/"
        self.assertEqual(sorted(base + p for p in [
            "environments/mycloud-prod/.kayobe-environment",
            "environments/mycloud-staging/.kayobe-environment",
            "globals.yml",
            "inventory/gis",
            "inventory/group_vars/compute/network-interfaces",
            "inventory/group_vars/controllers/network-interfaces",
            "inventory/group_vars/gis/bmc",
            "inventory/groups",
            "kolla/config/cinder/ceph.conf",
            "kolla/config/cinder/cinder-volume/ceph-ec.client.cinder.keyring",
            "kolla/config/cinder/cinder-volume/ceph.client.cinder.keyring",
            "kolla/config/neutron.conf",
            "kolla/config/nova.conf",
            "kolla/config/nova/ceph.conf",
            "kolla/config/nova/nova-api.conf",
            "kolla/config/nova/nova-compute-ironic.conf",
            "kolla/globals.yml",
            "seed.yml",
            "site-tools.yml",
        ]), self._paths(report.moved))
        self.assertEqual(sorted(base + p for p in [
            "ansible/site-motd.yml",
            "hooks/overcloud-host-configure/post.d/50-site-motd.yml",
            "overcloud-introspection-data/ctl1.json",
        ]), self._paths(report.kept))
        shared = "environments/mycloud-shared/"
        # The site's section heading and commented-out alternative move.
        self.assertIn("# Site local configuration.\nsite_growroot_group:",
                      self.config.read(shared + "globals.yml"))
        self.assertIn('#seed_firewalld_zones: "{{ site_firewalld_zones }}"'
                      "\nseed_firewalld_zones:",
                      self.config.read(shared + "seed.yml"))
        self.assertIn("# Site groups.\n[gpu]\n",
                      self.config.read(shared + "inventory/groups"))
        # INI options move with their comments, including a commented-out
        # option, and those outside a Jinja block.
        nova = self.config.read(shared + "kolla/config/nova.conf")
        self.assertIn("# Longer RPC timeouts, for slow switch drivers.\n"
                      "rpc_response_timeout = 360\n", nova)
        self.assertIn("#enabled_filters = ComputeFilter,ImageProperties"
                      "Filter\nenable_isolated_aggregate_filtering = True\n",
                      nova)
        self.assertIn("[ironic]\napi_max_retries = 120\n", self.config.read(
            shared + "kolla/config/nova/nova-compute-ironic.conf"))
        # Symlinks are recreated, to the moved file or the base file.
        config = "kolla/config/"
        for link, linked in (
                ("nova/ceph.conf", shared + config + "cinder/ceph.conf"),
                ("cinder/cinder-volume/ceph-ec.client.cinder.keyring",
                 shared + config +
                 "cinder/cinder-volume/ceph.client.cinder.keyring"),
                ("nova/nova-api.conf", config + "nova.conf")):
            path = self.config.path(shared + config + link)
            self.assertTrue(os.path.islink(path), link)
            self.assertEqual(os.path.realpath(self.config.path(linked)),
                             os.path.realpath(path))
        # Templated variables move with the Jinja lines in their values,
        # and inside the {% if %} blocks around them.
        kolla_globals = self.config.read(shared + "kolla/globals.yml")
        self.assertIn(
            "# Ceph manager exporter endpoints.\n"
            "{% if groups['mgrs'] | default([]) | length > 0 %}\n"
            "mgr_endpoints:\n{% for host in groups['mgrs'] %}\n"
            "  - \"{{ host }}:9284\"\n{% endfor %}\n{% endif %}\n",
            kolla_globals)
        self.assertIn(
            "# Site exporter endpoints.\nsite_endpoints:\n"
            "{% for host in groups['monitoring'] %}\n", kolla_globals)
        self.assertIn(
            "# Site template, not rendered.\n{% raw %}\n"
            "site_template: \"{{ not_rendered }}\"\n{% endraw %}\n",
            kolla_globals)
        # A comment above no moved variable is dropped, with a note.
        self.assertIn("were dropped: # Site: see ticket 42.",
                      "\n".join(report.notes))
        # Apart from the files kept, the base configuration is the baseline.
        self.assertEqual(
            self._paths(report.kept),
            sorted(self.config.git(
                "diff", "--name-only", "baseline", "--", ".",
                ":(exclude)etc/kayobe/environments").split()))
        for env in self.ENVIRONMENTS:
            self.assertEqual(["mycloud-shared"],
                             self.config.dependencies(env))

        # Run again: nothing more to move.
        self.config.git("add", "-A", "-f", ".")
        self.config.commit("Migrated")
        report = self._migrate()
        self.assertEqual([], report.moved)
        self.assertEqual([], report.manual)
