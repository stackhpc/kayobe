.. _multiple-environments:

=====================
Multiple Environments
=====================

Sometimes it can be useful to support deployment of multiple environments from
a single Kayobe configuration. Most commonly this is to support a deployment
pipeline, such as the traditional development, test, staging and production
combination. Since the Wallaby release, it is possible to include multiple
environments within a single Kayobe configuration, each providing its own
Ansible inventory and variables. This section describes how to use multiple
environments with Kayobe.

Defining Kayobe Environments
============================

By default, a Kayobe configuration directory contains a single environment,
represented by the Ansible inventory located at
``$KAYOBE_CONFIG_PATH/inventory``, extra variables files
(``$KAYOBE_CONFIG_PATH/*.yml``), custom Ansible playbooks and hooks, and Kolla
configuration.

Supporting multiple environments is done through a
``$KAYOBE_CONFIG_PATH/environments`` directory, under which each directory
represents a different environment.  Each environment contains its own Ansible
inventory, extra variable files, hooks, and Kolla configuration. The following
layout shows two environments called ``staging`` and ``production`` within a
single Kayobe configuration.

.. code-block:: text

   $KAYOBE_CONFIG_PATH/
   └── environments/
       ├── production/
       │   ├── hooks/
       │   │   └── overcloud-service-deploy/
       │   │       └── pre.d/
       │   │           └── 1-prep-stuff.yml
       │   ├── inventory/
       │   │   ├── groups
       │   │   ├── group_vars/
       │   │   ├── hosts
       │   │   ├── host_vars/
       │   │   └── overcloud
       │   ├── kolla/
       │   │   ├── config/
       │   │   ├── globals.yml
       │   │   └── passwords.yml
       │   ├── network-allocation.yml
       │   ├── networks.yml
       │   └── overcloud.yml
       └── staging/
           ├── inventory/
           │   ├── groups
           │   ├── group_vars/
           │   ├── hosts
           │   ├── host_vars/
           │   └── overcloud
           ├── kolla/
           │   ├── config/
           │   ├── globals.yml
           │   └── passwords.yml
           ├── network-allocation.yml
           ├── networks.yml
           └── overcloud.yml

Naming
------

The environment name ``kayobe`` is reserved for internal use. The name should
be a valid directory name, otherwise there are no other restrictions.

Ansible Inventories
-------------------

Each environment can include its own inventory, which overrides any variable
declaration done in the shared inventory. Typically, a shared inventory may be
used to define groups and group variables, while hosts and host variables would
be set in environment inventories. The following layout (ignoring non-inventory
files) shows an example of multiple inventories.

.. code-block:: text

   $KAYOBE_CONFIG_PATH/
   ├── environments/
   │   ├── production/
   │   │   ├── inventory/
   │   │   │   ├── hosts
   │   │   │   ├── host_vars/
   │   │   │   └── overcloud
   │   └── staging/
   │       ├── inventory/
   │       │   ├── hosts
   │       │   ├── host_vars/
   │       │   └── overcloud
   └── inventory/
       ├── groups
       └── group_vars/

Custom Kolla Ansible inventories
--------------------------------

Kayobe has a :ref:`feature <custom_kolla_inventory>` to pass through
additional inventories to Kolla Ansible. When using multiple environments,
these are passed though as additional inventories to Ansible. The ordering is
such that the inventory in the base layer of kayobe config overrides the
internal kayobe inventory, and inventory in the environment overrides inventory
in the base layer:

.. code-block:: bash

   ansible-playbook -i <internal kayobe inventory> -i <inventory from base layer> -i <inventory from environment>

See :ref:`custom_kolla_inventory` for more details.

Shared Extra Variables Files
----------------------------

All of the extra variables files in the Kayobe configuration directory
(``$KAYOBE_CONFIG_PATH/*.yml``) are shared between all environments. Each
environment can override these extra variables through environment-specific
extra variables files
(``$KAYOBE_CONFIG_PATH/environments/<environment>/*.yml``).

This means that all configuration in shared extra variable files must apply to
all environments. Where configuration differs between environments, move the
configuration to extra variables files under each environment.

For example, to add environment-specific DNS configuration for variables in
``dns.yml``, set these variables in
``$KAYOBE_CONFIG_PATH/environments/<environment>/dns.yml``:

.. code-block:: text

   $KAYOBE_CONFIG_PATH/
   ├── dns.yml
   └── environments/
       ├── production/
       │   ├── dns.yml
       └── staging/
           └── dns.yml

Network Configuration
^^^^^^^^^^^^^^^^^^^^^

Networking is an area in which configuration is typically specific to an
environment. There are two main global configuration files that need to be
considered: ``networks.yml`` and ``network-allocation.yml``.

Move the environment-specific parts of this configuration to
environment-specific extra variables files:

* ``networks.yml`` -> ``$KAYOBE_CONFIG_PATH/environments/<environment>/networks.yml``
* ``network-allocation.yml`` -> ``$KAYOBE_CONFIG_PATH/environments/<environment>/network-allocation.yml``

Other network configuration that may differ between environments includes:

* DNS (``dns.yml``)
* network interface names, which may be set via group variables in environment
  inventories

Other Configuration
^^^^^^^^^^^^^^^^^^^

Typically it is necessary to customise ``overcloud_group_hosts_map`` in each
environment. This is done via the ``overcloud.yml`` file documented in
:ref:`control-plane-service-placement`.

When using baremetal compute nodes, allocation of TCP ports for serial console
functionality is typically specific to an environment
(``console-allocation.yml``). This file is automatically managed by Kayobe,
like the ``network-allocation.yml`` file.

Kolla Configuration
-------------------

In the Wallaby release, Kolla configuration was independent in each
environment. The Xena release supported combining environment-specific
and shared configuration file content for the following subset of the files:

* ``kolla/config/bifrost/bifrost.yml``
* ``kolla/config/bifrost/dib.yml``
* ``kolla/config/bifrost/servers.yml``
* ``kolla/globals.yml``
* ``kolla/kolla-build.conf``
* ``kolla/repos.yml`` or ``kolla/repos.yaml``

The Antelope release expands upon this list to add support for combining Kolla
Ansible custom service configuration. This behaviour is configured using two
variables:

* ``kolla_openstack_custom_config_include_globs``: Specifies which files are
  considered when templating the Kolla configuration. The Kayobe defaults
  are set using ``kolla_openstack_custom_config_include_globs_default``.
  An optional list of additional globs can be set using:
  ``kolla_openstack_custom_config_include_globs_extra``. These are
  combined with ``kolla_openstack_custom_config_include_globs_default``
  to produce ``kolla_openstack_custom_config_include_globs``.
  Each list entry is a dictionary with the following keys:

   * ``enabled``: Boolean which determines if this rule is used. Set to
     ``false`` to disable the rule.
   * ``glob``: String glob matching a relative path in the ``kolla/config``
     directory

   An example of such a rule:

   .. code-block:: yaml

      enabled: '{{ kolla_enable_aodh | bool }}'
      glob: aodh/**

* ``kolla_openstack_custom_config_rules``: List of rules that specify the
  strategy to use when generating a particular file. The Kayobe defaults
  are set using ``kolla_openstack_custom_config_rules_default``.
  An optional list of additional rules can be set using:
  ``kolla_openstack_custom_config_rules_extra``. These are
  combined with ``kolla_openstack_custom_config_rules_default``
  to produce ``kolla_openstack_custom_config_rules``.
  Each list entry is a dictionary with the format:

   * ``glob``: A glob matching files for this rule to match on (relative to the
     search path)
   * ``priority``: The rules are processed in increasing priority order with the
     first rule matching taking effect
   * ``strategy``: How to process the matched file. One of ``copy``,
     ``concat``, ``template``, ``merge_configs``, ``merge_yaml``
   * ``params``: Optional list of additional params to pass to module enacting
     the strategy

   An example of such a rule:

   .. code-block:: yaml

      glob: a/path/test.yml
      strategy: merge_yaml
      priority: 1000
      params:
        extend_lists: true

The Kayobe defaults fallback to using the ``template`` strategy, with a
priority of 65535. To override this behaviour configure a rule with a lower
priority e.g:

   .. code-block:: yaml

      glob: horizon/themes/**
      strategy: copy
      priority: 1000

The default INI merging strategy can be configured using:
``kolla_openstack_custom_config_ini_merge_strategy_default``. It defaults to ``concat``
for backwards compatibility. An alternative strategy is ``merge_configs`` which will
merge the two INI files so that values set in the environment take precedence over values
set in the shared files. The caveat with the ``merge_configs`` strategy is that files
must template to valid INI. This is mostly an issue when you use raw Jinja
tags, for example:

   .. code-block:: ini

      [defaults]
      {% raw %}
      {% if inventory_hostname in 'compute' %}
      foo=bar
      {% else %}
      foo=baz
      {% endif %}
      {% endraw %}

After the first round of templating by Kayobe the raw tags are stripped. This leaves:

   .. code-block:: ini

      [defaults]
      {% if inventory_hostname in 'compute' %}
      foo=bar
      {% else %}
      foo=baz
      {% endif %}

Which isn't valid INI (due to the Jinja if blocks) and cannot be merged. In most cases
the templating can be refactored:

   .. code-block:: ini

      [defaults]
      {% raw %}
      foo={{ 'bar' if inventory_hostname in 'compute' else 'baz' }}
      {% endraw %}

Alternatively, you can use Kolla host or group variables.

Disabling the default rules
^^^^^^^^^^^^^^^^^^^^^^^^^^^

There are some convenience variables to disable a subset of the
rules in ``kolla_openstack_custom_config_rules_default``:

* ``kolla_openstack_custom_config_rules_default_remove``: Allows you remove
  a rule by matching on the glob:

   .. code-block:: yaml

      kolla_openstack_custom_config_rules_default_remove:
         - "**/*.ini"

* ``kolla_openstack_custom_config_merge_configs_enabled``: Enables rules for
  matching INI files. Default is ``true``.

* ``kolla_openstack_custom_config_merge_yaml_enabled``: Enables rules for
  matching YAML files. Default is ``true``.

These allow you to more easily keep in sync with the upstream defaults. If
you had an override on ``kolla_openstack_custom_config_rules``, that
replicated most of ``kolla_openstack_custom_config_rules_default`` you'd have
to keep this in sync with the upstream kayobe defaults.

Search paths
^^^^^^^^^^^^

When merging config files the following locations are "searched" to find
files with an identical relative path:

- ``<environment-path>/kolla/config``
- ``<shared-files-path>/kolla/config``
- ``<kolla-openstack-role-path>/templates/kolla/config``

Not all strategies use all of the files when generating the kolla config.
For instance, the copy strategy will use the first file found when searching
each of the paths.

There is a feature flag: ``kolla_openstack_custom_config_environment_merging_enabled``,
that may be set to ``false`` to prevent Kayobe searching the shared files path
when merging configs. This is to replicate the legacy behaviour where the
environment Kolla custom service configuration was not merged with the base
layer. We still merge the files with Kayobe's defaults in the
``kolla-openstack`` role's internal templates.

Managing Independent Environment Files
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

For files that are independent in each environment, i.e. they do not support
combining the environment-specific and shared configuration file content, there
are some techniques that may be used to avoid duplication.

For example, symbolic links can be used to share common variable definitions.
It is advised to avoid sharing credentials between environments by making each
Kolla ``passwords.yml`` file unique.

Custom Ansible Playbooks
------------------------

:doc:`Custom Ansible playbooks <custom-ansible-playbooks>`, roles and
requirements file under ``$KAYOBE_CONFIG_PATH/ansible`` are currently shared
across all environments.

Hooks
-----

Prior to the Caracal 16.0.0 release, :ref:`hooks <custom-playbooks-hooks>` were
shared across all environments.  Since Caracal it is possible to define hooks
on a per-environment basis. Hooks are collected from all environments and the
base configuration. Where multiple hooks exist with the same name, the
environment's hook takes precedence and *replaces* the other hooks. Execution
order follows the normal rules, regardless of where each hook is defined.

For example, the base configuration defines the following hooks:

* ``$KAYOBE_CONFIG_PATH/hooks/overcloud-service-deploy/pre.d/1-base.yml``
* ``$KAYOBE_CONFIG_PATH/hooks/overcloud-service-deploy/pre.d/2-both.yml``

The environment defines the following hooks:

* ``$KAYOBE_CONFIG_PATH/environments/env/hooks/overcloud-service-deploy/pre.d/2-both.yml``
* ``$KAYOBE_CONFIG_PATH/environments/env/hooks/overcloud-service-deploy/pre.d/3-env.yml``

The following hooks will execute in the order shown:

* ``$KAYOBE_CONFIG_PATH/hooks/overcloud-service-deploy/pre.d/1-base.yml``
* ``$KAYOBE_CONFIG_PATH/environments/env/hooks/overcloud-service-deploy/pre.d/2-both.yml``
* ``$KAYOBE_CONFIG_PATH/environments/env/hooks/overcloud-service-deploy/pre.d/3-env.yml``

Ansible Configuration
---------------------

Ansible configuration at ``$KAYOBE_CONFIG_PATH/ansible.cfg`` or
``$KAYOBE_CONFIG_PATH/kolla/ansible.cfg`` is currently shared across all
environments.

Dynamic Variable Definitions
----------------------------

It may be beneficial to define variables in a file shared by multiple
environments, but still set variables to different values based on the
environment. The Kayobe environment in use can be retrieved within Ansible via
the ``kayobe_environment`` variable. For example, some variables from
``$KAYOBE_CONFIG_PATH/networks.yml`` could be shared in the following way:

.. code-block:: yaml
   :caption: ``$KAYOBE_CONFIG_PATH/networks.yml``

   external_net_fqdn: "{{ kayobe_environment }}-api.example.com"

This would configure the external FQDN for the staging environment at
``staging-api.example.com``, while the production external FQDN would be at
``production-api.example.com``.

Environment Dependencies
------------------------

Since the Antelope 14.0.0 release, multiple environments can be layered on top
of each of each other by declaring dependencies in a ``.kayobe-environment``
file located in the environment subdirectory. For example:

.. code-block:: yaml
   :caption: ``$KAYOBE_CONFIG_PATH/environments/environment-C/.kayobe-environment``

   dependencies:
     - environment-B

.. code-block:: yaml
   :caption: ``$KAYOBE_CONFIG_PATH/environments/environment-B/.kayobe-environment``

   dependencies:
     - environment-A

Kayobe uses a dependency resolver to order these environments into a linear
chain. Any dependency cycles in will result in an error. Using the example
above the chain would be resolved to:

.. code-block:: text

   C -> B -> A

Where C is the environment with highest precedence. Kayobe will make sure to
include the inventory and extra-vars in an order matching this chain when
running any playbooks.

Mixin environments
^^^^^^^^^^^^^^^^^^

Environment dependencies can be used to design fragments of re-useable
configuration that can be shared across multiple environments. For example:

.. code-block:: yaml
   :caption: ``$KAYOBE_CONFIG_PATH/environments/environment-A/.kayobe-environment``

   dependencies:
     - environment-mixin-1
     - environment-mixin-2
     - environment-mixin-3

In this case, each environment dependency could provide the configuration
necessary for one or more features. The mixin environments do not necessarily
need to define any dependencies between them. Kayobe orders environments so
that each one takes precedence over its dependencies. Where there is no
dependency between two environments, the one listed later in
``dependencies`` takes precedence. In the example above, a variable set in
both ``environment-mixin-1`` and ``environment-mixin-3`` takes the value from
``environment-mixin-3``, and ``environment-A`` takes precedence over all three.

Final Considerations
--------------------

While it's clearly desirable to keep staging functionally as close to
production, this is not always possible due to resource constraints and other
factors. Test and development environments can deviate further, perhaps only
providing a subset of the functionality available in production, in a
substantially different environment. In these cases it will clearly be
necessary to use environment-specific configuration in a number of files. We
can't cover all the cases here, but hopefully we've provided a set of
techniques that can be used.

Using Kayobe Environments
=========================

Once environments are defined, Kayobe can be instructed to manage them with the
``$KAYOBE_ENVIRONMENT`` environment variable or the ``--environment``
command-line argument:

.. code-block:: console

   (kayobe) $ kayobe control host bootstrap --environment staging

.. code-block:: console

   (kayobe) $ export KAYOBE_ENVIRONMENT=staging
   (kayobe) $ kayobe control host bootstrap

The ``kayobe-env`` environment file in ``kayobe-config`` can also take an
``--environment`` argument, which exports the ``KAYOBE_ENVIRONMENT``
environment variable.

.. code-block:: console

   (kayobe) $ source kayobe-env --environment staging
   (kayobe) $ kayobe control host bootstrap

Finally, an environment name can be specified under
``$KAYOBE_CONFIG_ROOT/.environment``, which will be used by the ``kayobe-env``
script if no ``--environment`` argument is used. This is particularly useful
when using a separate branch for each environment.

.. code-block:: console

   (kayobe) $ echo "staging" > .environment
   (kayobe) $ source kayobe-env
   (kayobe) $ kayobe control host bootstrap

.. warning::

   The locations of the Kolla Ansible source code and Python virtual
   environment remain the same for all environments when using the
   ``kayobe-env`` file. When using the same control host to manage multiple
   environments with different versions of Kolla Ansible, clone the Kayobe
   configuration in different locations, so that Kolla Ansible source
   repositories and Python virtual environments will not conflict with each
   other. The generated Kolla Ansible configuration is also shared: Kayobe will
   store the name of the active environment under
   ``$KOLLA_CONFIG_PATH/.environment`` and produce a warning if a conflict is
   detected.

Migrating to Kayobe Environments
================================

Kayobe users already managing multiple environments will already have multiple
Kayobe configurations, whether in separate repositories or in different
branches of the same repository. Kayobe provides the ``kayobe environment
create`` command to help migrating to a common repository and branch with
multiple environments. For example, the following commands will create two new
environments for production and staging based on existing Kayobe
configurations.

.. code-block:: console

   (kayobe) $ kayobe environment create --source-config-path ~/kayobe-config-prod/etc/kayobe \
                  --environment production
   (kayobe) $ kayobe environment create --source-config-path ~/kayobe-config-staging/etc/kayobe \
                  --environment staging

This command recursively copies files and directories (except the
``environments`` directory if one exists) under the existing configuration to a
new environment. Merging shared configuration must be done manually.

Moving site changes out of the base configuration
-------------------------------------------------

Kayobe configurations are often based on a branch of an upstream
configuration, such as ``kayobe-config``, which is merged to pick up changes.
Site changes made directly to the base configuration (``etc/kayobe/``) then
conflict with upstream changes on every merge. Keeping all site
configuration in environments avoids this, and the ``--baseline`` option of
``kayobe environment create`` helps to get there:

.. code-block:: console

   (kayobe) $ kayobe environment create --baseline origin/master --environment mycloud

``--environment`` names a site environment to get the moved configuration,
and is required. With one, as is common, the configuration moves into that
environment. It is created if it does not exist and there are no site
environments yet. Otherwise a name that is not a site environment is
refused, as it is likely a typo: to use a new environment, add its
``.kayobe-environment`` file, containing ``dependencies: []``, and commit it
first. Give it once for each of
several, for example ``--environment mycloud-prod --environment
mycloud-staging``, to move the configuration into an environment they share.
``KAYOBE_ENVIRONMENT`` is not used.

The argument is a git reference for the configuration that the site is based
on, usually the upstream branch it merges. Kayobe finds the last commit that
the site's branch has in common with it (its merge base), so changes made
upstream since the site last merged the branch are not mistaken for site
changes. It then creates an environment from the site's changes to the base
configuration since that commit:

* Variables in ``etc/kayobe/*.yml``, ``kolla/globals.yml`` and inventory
  ``group_vars`` and ``host_vars`` files: only the variables the site added
  or changed are moved, with the comments above them.
* Options in INI files under ``kolla/config`` that Kayobe's default custom
  config rules combine across environments, such as ``nova.conf``, and in
  ``kolla/kolla-build.conf``: only the options the site added are moved,
  with their comments. Kayobe concatenates these files, so a changed option
  would reach the service with both values, and is reported instead. So are
  files that repeat an option, which may be a multi-valued option. Files
  that the rules copy or template instead, such as ``keepalived.conf``, are
  replaced by the most specific copy, so their changes are reported. So are
  files that an extra rule in ``kolla_openstack_custom_config_rules_extra``
  applies to first, and all changes under ``kolla/config`` if any other
  ``kolla_openstack_custom_config_*`` variable is set to anything but its
  default behaviour, in the base configuration or an environment the site's
  environments use.
* Inventory files such as ``inventory/groups``: the hosts, groups, child
  groups and group variables the site added or changed are moved into an
  inventory file of the same name in the environment, with their comments.
  A host added to a group that other inventory files also list hosts in
  comes after theirs once moved, which changes the order of the group's
  hosts, but not which hosts are in it.
  Ansible combines the base and environment inventories, so the hosts are in
  the same groups, and the environment's group variables take precedence as
  the site's changed values did.
* In a templated file such as ``kolla/globals.yml``, a variable moves with
  the Jinja lines in its value, such as a ``{% for %}`` loop over its items,
  and inside the ``{% if %}`` and ``{% raw %}`` blocks around it, so the
  environment sets it under the same conditions, to the same value. Blocks
  the site added around only moved variables move with them. A changed
  ``{% if %}`` condition cannot move, as the base file is still rendered
  with the baseline's: make that change in the baseline itself.
* Files the site added under ``kolla/config`` or as ``etc/kayobe/*.yml``
  are moved as they are. A symlink the site added to another file in the
  configuration is recreated in the environment, linking to that file's
  new place if it moved too, or to the base file if not. A link to a file
  whose changes moved into the environment is left for you, as the base
  file now has the baseline's content, unless it is a service's file
  linking to the service's file above it, such as ``nova/nova-api.conf``
  to ``nova.conf``, which Kolla merges in too.
* Files the site added under ``inventory``, which the baseline does not
  have, such as an inventory file for a group of hosts and its
  ``group_vars``, are moved whole, without the checks above. Ansible reads
  the environment's inventory after the base configuration's, so where
  several inventory files add hosts or child groups to the same group, the
  order of its hosts may change, and where the moved ``group_vars`` set a
  variable that another group also sets, the moved value may now win. Check
  the inventory with ``kayobe configuration dump`` if either matters.

Hooks and custom playbooks under ``hooks/`` and ``ansible/`` stay in the
base configuration, as do other files the site added that the baseline does
not have, such as introspection data. They do not conflict with the
baseline, and are listed for information.

The base files are restored to the baseline, and each site environment gets
the environment holding the moved configuration as its first dependency. As
the first dependency has the lowest precedence, the moved configuration keeps
the precedence it had in the base configuration, below the site environments
and any other environments they depend on.

The command can be run again at any time, for example after merging a new
baseline, to move any further changes to the base configuration. It is
idempotent: when there is nothing new to move, it changes nothing.

The environment that receives the configuration is chosen as follows:

* With one ``--environment``, that environment. If it has dependencies,
  the moved configuration would take precedence over theirs, and the command
  fails: name a new environment for it to depend on with
  ``--shared-environment``.
* With more than one, an environment they all depend on, which is:

  * With ``--shared-environment``, the named environment. If it already
    exists, it must have no dependencies, and must already be the first
    dependency of every site environment. Otherwise, moving configuration
    into it could change precedence, or give other environments its
    configuration, and the command fails.
  * Otherwise, if exactly one environment is the lowest precedence
    dependency of all the site environments, that one. This is how a later
    run finds the environment created by an earlier one, or an existing
    shared environment.
  * Otherwise, if no site environment depends on another, a new environment
    named after the common prefix of the site environments, for example
    ``mycloud-shared`` for ``mycloud-dev``, ``mycloud-staging`` and
    ``mycloud-production``, or ``site-shared`` if there is no common prefix.
  * Otherwise the choice is ambiguous, and ``--shared-environment`` must be
    given. Naming a new environment always works: it is created below all
    the others.

A site environment added after the shared one, which does not depend on it,
would gain the shared configuration if it did. The command does not decide
that: it reports the environment, so that its first dependency can be added
by hand if it should have the shared configuration.

The moved configuration then applies only through the site environments.
Deployments with no environment, or with an environment from the baseline,
no longer get it.

If the configuration has no site environments, use the new environment from
then on, for example by setting ``KAYOBE_ENVIRONMENT``.

When an existing environment already sets a variable that the base
configuration also sets, the environment's value took precedence, so it is
kept and the base value is dropped. The same goes for options in
``kolla/kolla-build.conf``, which Kayobe merges. Files under
``kolla/config`` are concatenated instead, so both values reached the
service, and an option set in both is reported.

Kayobe loads variable files in sorted order, so a variable set in two base
files takes its value from the later one. Moving a variable into an
environment makes it override every base file, so a variable that a later
base file also sets is not moved from the earlier file. The same applies to
the ``group_vars`` and ``host_vars`` files of a group or host. Ansible also
combines ``group_vars`` one inventory at a time, so a group variable moved
into an environment's inventory would override every other group's, however
deep. A group variable that another group, other than ``all``, also sets is
not moved if a host is in both groups, in the inventory of any site
environment, as loaded by ``ansible-inventory --graph``. If the inventory
cannot be loaded, such a variable is not moved. Nor is a host's inline variable that another inventory file sets
for the same host.

Some changes cannot be moved automatically, and are reported for manual
attention with the files left as they are. These include files the site
deleted, variables the site removed (an environment cannot unset a
variable), hosts and groups the site removed from an inventory file or whose
inline variables it removed (an environment can only add to the inventory),
hosts added before baseline hosts in the same file, and reordered hosts
(an environment's hosts come after the base configuration's, and plays may
use the first host of a group), group variables that another inventory file
also sets,
inventory scripts, keys removed from a dict in ``kolla/globals.yml`` (which
Kayobe deep merges), variables inside a Jinja block other than
``{% if %}``, such as ``{% for %}``, or after ``{% else %}``, changes to
Jinja lines outside the variables, variables using a name that a Jinja
statement in the file defines, such as
``{% set %}``, variables set more than once in a templated file, hosts
listed more than once in a group, group or host variables in a file that
another file for the same group or host shadows,
changes to hooks or files under ``ansible/`` that are in the baseline, and
changes to the options inside the Jinja blocks of a templated INI file
(options added outside them move, as an environment's file is not rendered
with them, and moving a section header out of a block is allowed). The
IP allocation,
console allocation, Kolla passwords and certificate files are read only from
the active environment. If the site has environments, their base copies are
unused and are reported rather than moved. Otherwise they are copied into the
new environment and the base copies kept, so that a command run without an
environment does not generate new passwords or allocate IPs again. Remove
the base copies once every command uses the environment.

The command writes only to the environment that receives the
configuration and to the ``.kayobe-environment`` files of site environments,
never to an environment from the baseline. Every environment must be
committed, so that each gets the moved configuration, and none may have the same name as one the baseline has added
since the last commit in common with it. Git submodules are reported, and so
are inventory changes when another inventory file is YAML, and changes to
inventory sources in subdirectories of ``inventory``.

Variables files encrypted with Ansible Vault are read with the vault
password, given as for other Kayobe commands, for example with
``--vault-password-file``. They are moved whole or not at all, so their
contents are never written decrypted.

Comments move with the variable, option or entry below them, including
commented-out variables the site added, such as an alternative value. The
base file's placeholders, such as ``#seed_firewalld_zones:``, stay. A
section heading the site added, a block of comments with a blank line
before the variables or inventory groups below it, moves with the first of
them. Other comments
the site added to a file, such as a separate block of notes, or those above
a variable that an environment already sets, are dropped, as comments do not
change the configuration. The base file keeps the baseline's comments, and
the dropped ones are listed in the report's notes.

Other environments that are not in the baseline do not get the moved
configuration, and are listed in the report.

The command prints a report of the changes, grouped by kind, coloured on a
terminal unless ``NO_COLOR`` is set. Files kept in the base configuration,
which the baseline does not have and so need no attention, are only counted:
``kayobe -v environment create ...`` lists them. With ``--report-file`` the
full report is also written to a file, without colours.
Below each change that needs manual attention, it shows the site's changes to
that file, limited to the parts that change the variables, hosts or groups
named, where there are any.
With ``--diff``, the command changes nothing: it shows the changes it
would make, as a diff, followed by the report. ``--check`` also changes
nothing, and shows only the report.

The changes are left uncommitted for review. To check that the configuration
is unchanged, compare the output of ``kayobe configuration dump`` for each
environment before and after the migration.
