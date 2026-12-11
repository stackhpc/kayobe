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

"""Create a Kayobe environment from site changes to the base configuration.

A site's configuration is compared with the baseline configuration it was
last merged with. Variables, options and files the site added or changed in
the base configuration are moved into a new environment, and the base files
are restored to the baseline. Each existing site environment gets the new
environment as its first, and so lowest precedence, dependency: this keeps
the precedence the changes had in the base configuration.
"""

import configparser
import difflib
import functools
import logging
import os
import re
import shutil
import subprocess
import sys

from wcmatch import glob as wcglob
import yaml

from kayobe import exception
from kayobe import utils


LOG = logging.getLogger(__name__)

SHARED_SUFFIX = "shared"
DEFAULT_SHARED_ENVIRONMENT = "site-" + SHARED_SUFFIX

# Paths, relative to the configuration path, that Kayobe reads only from the
# active environment (via kayobe_env_config_path). They cannot be shared
# between environments, and a base copy is unused while an environment is
# active.
ACTIVE_ENVIRONMENT_FILES = {
    "console-allocation.yml",
    "kolla/passwords.yml",
    "network-allocation.yml",
}
ACTIVE_ENVIRONMENT_PREFIXES = (
    "certificates/",
    "kolla/certificates/",
    "kolla/config/swift/",
)

INI_SUFFIXES = (".cfg", ".conf", ".ini")
YAML_SUFFIXES = (".json", ".yaml", ".yml")
SYMLINK_MODE = "120000"

# The default custom config rules decide how Kayobe combines each file under
# kolla/config across the base configuration and environments. Those whose
# strategy is this default INI strategy, "concat" or "merge_configs", let an
# environment add or override options. Other files, such as those copied or
# templated, are replaced by the most specific copy, so their options cannot
# be moved on their own.
KOLLA_CONFIG_INI_STRATEGY = \
    "kolla_openstack_custom_config_ini_merge_strategy_default"
# Variables that change the custom config rules or where Kayobe reads
# kolla/config from. If a site sets any, it may not merge files as above.
KOLLA_CONFIG_SETTINGS = re.compile(
    r"^kolla_openstack_custom_config_\w+\s*:", re.MULTILINE)
# Settings with values that keep the behaviour above.
KOLLA_CONFIG_DEFAULTS = {
    "kolla_openstack_custom_config_environment_merging_enabled": [True],
    "kolla_openstack_custom_config_merge_configs_enabled": [True],
    "kolla_openstack_custom_config_ini_merge_strategy_default": [
        "concat", "merge_configs"],
}

# Commented-out variables, such as "#kolla_foo:" or "#option = value". These
# are not carried over with the comments above a variable.
COMMENTED_VARIABLE = re.compile(
    r"^(#[a-z_][a-z0-9_]*:(\s|$)|[#;] ?[a-z_][\w.-]* ?=)")
MOVED_FROM = "# Moved from "
# Set in every Kayobe configuration file, whose value does not matter, so
# which file's value wins does not matter either.
DUMMY_VARIABLE = "workaround_ansible_issue_8743"
# Marks an environment that this created, so that a later run can find it.
CREATED_BY = "# Created by kayobe environment create --baseline"


class _Loader(yaml.SafeLoader):
    """YAML loader that treats any tag, such as !vault, as plain data."""


# A tagged value, such as a !vault secret, compares by its tag and content.
_Loader.add_multi_constructor(
    "", lambda loader, suffix, node: (suffix, yaml.serialize(node)))

# Jinja tags that open and close a block, such as {% if %} and {% endif %}.
# A {% set %} with no "=" is the block form, ended by {% endset %}. Jinja
# comments, {# ... #}, may also span lines.
JINJA_BLOCK_START = re.compile(
    r"{%[-+]?\s*(?:(?:if|for|macro|call|filter|block|raw|with|autoescape)\b|"
    r"set\s+[\w\s,]+-?%})|{#")
JINJA_BLOCK_END = re.compile(
    r"{%[-+]?\s*end(?:if|for|macro|call|filter|block|raw|with|autoescape|"
    r"set)\b|#}")


# ANSI colour codes.
BOLD, RED, GREEN, YELLOW, BLUE, CYAN = "1", "31", "32", "33", "34", "36"


def _style(text, *codes):
    return "\033[%sm%s\033[0m" % (";".join(codes), text)


def diff_line(line, color=False):
    """A line of a unified diff, coloured as git colours it if color."""
    if not color:
        return line
    for prefix, colour in (("+++", BOLD), ("---", BOLD), ("diff ", BOLD),
                           ("@@", CYAN), ("+", GREEN), ("-", RED)):
        if line.startswith(prefix):
            return _style(line, colour)
    return line


# Most lines of the site's changes shown with each item for manual attention.
DETAIL_LINES = 40


def _diff_hunks(diff):
    """Split a unified diff of one file into hunks, as lists of lines."""
    hunks = []
    for line in diff.splitlines():
        if line.startswith("@@"):
            hunks.append([line])
        elif hunks and not line.startswith("\\"):
            hunks[-1].append(line)
    return hunks


def _hunk_keys(hunk):
    """Names of the variables, hosts and groups that a hunk changes."""
    keys = set()
    for line in hunk[1:]:
        match = re.match(r"[-+]\s*\[?([\w.-]+)", line)
        if match:
            keys.add(match.group(1))
    return keys


class MigrationReport(object):
    """Outcome of a migration."""

    def __init__(self, target_environment):
        self.target_environment = target_environment
        self.moved = []
        self.notes = []
        self.kept = []
        self.manual = []
        # Index in manual -> lines of the site's changes it is about.
        self.details = {}
        # For a dry run, the changes it would have made, as a diff.
        self.dry_run = False
        self.diff = ""

    def text(self, color=False, verbose=True):
        """The report as text, grouped by kind of change.

        :param color: whether to add ANSI colours, for a terminal.
        :param verbose: whether to list the files kept in the base
            configuration, which the baseline does not have, so need no
            attention. Otherwise they are only counted.
        """
        style = _style if color else (lambda text, *codes: text)
        out = [style("%s site changes to the base configuration into "
                     "environment %s" % (
                         "Dry run, nothing changed: would move"
                         if self.dry_run else "Moving",
                         self.target_environment), BOLD)]
        for heading, colour, messages in (
                ("Moved", GREEN, self.moved),
                ("Notes", CYAN, self.notes),
                ("Kept in the base configuration", BLUE,
                 self.kept if verbose else []),
                ("Needs manual attention", YELLOW, self.manual)):
            if not messages:
                continue
            out += ["", style("%s (%d)" % (heading, len(messages)), BOLD,
                              colour)]
            for i, message in enumerate(messages):
                path, sep, rest = message.partition(": ")
                out.append("  " + (style(path, BOLD) + sep + rest
                                   if sep else message))
                if messages is self.manual:
                    out += ["      " + diff_line(line, color)
                            for line in self.details.get(i, [])]
        summary = "%d moved, %d kept%s, %d need%s manual attention" % (
            len(self.moved), len(self.kept),
            " (list them with -v)" if self.kept and not verbose else "",
            len(self.manual), "s" if len(self.manual) == 1 else "")
        out += ["", style(summary, BOLD, YELLOW if self.manual else GREEN)]
        return "".join(line + "\n" for line in out)


def _load_yaml(text):
    data = yaml.load(text, Loader=_Loader) if text is not None else None
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError("not a mapping")
    return data


def _glob_match(pattern, path):
    """Match a path against a glob as Kayobe's custom config rules do."""
    return wcglob.globmatch(path, pattern, flags=wcglob.GLOBSTAR)


@functools.lru_cache()
def default_kolla_config_rules():
    """Kayobe's default custom config rules, from the kolla-openstack role."""
    path = utils.get_data_files_path(
        "ansible", "roles", "kolla-openstack", "defaults", "main.yml")
    with open(path, encoding="utf-8") as f:
        defaults = yaml.safe_load(f)
    return defaults["kolla_openstack_custom_config_rules_default"]


def matching_kolla_config_rule(rules, path):
    """The rule that decides how Kayobe combines a kolla/config file.

    As Kayobe applies them: the first enabled rule that matches, in order of
    priority. The default rules' "enabled" values are templates, which are
    true with the default settings.

    :param rules: a list of (rule, where the rule is set, or None for a
        default rule).
    :returns: the rule and where it is set, or (None, None).
    """
    for rule, where in sorted(rules, key=lambda r: r[0]["priority"]):
        if rule.get("enabled", True) is not False and \
                _glob_match(rule["glob"], path):
            return rule, where
    return None, None


def is_merged_kolla_config(path):
    """Whether Kayobe combines a kolla/config file as INI by default."""
    rule, _ = matching_kolla_config_rule(
        [(rule, None) for rule in default_kolla_config_rules()], path)
    return rule is not None and \
        KOLLA_CONFIG_INI_STRATEGY in str(rule["strategy"])


def _value_end(lines, i):
    """End of the value of the top-level key on line i.

    The value runs through indented and list item lines. Blank lines and
    comment lines at column 0 are part of it only when more of the value
    follows them. So are Jinja lines at column 0 that directly follow a line
    of the value, such as a {% for %} loop over its items, or a } that ends
    it, if the Jinja blocks among them are closed there too.
    """
    # end is after the last line of the value found so far, and last after
    # the last line read that a Jinja line can directly follow.
    end = last = j = i + 1
    depth = 0
    # Only a value that continues past the key's line can hold Jinja lines.
    key_line = lines[i].split("#", 1)[0].rstrip()
    continues = key_line.endswith((":", "{", "["))
    while j < len(lines):
        line = lines[j]
        change = len(JINJA_BLOCK_START.findall(line)) - len(
            JINJA_BLOCK_END.findall(line))
        # A statement on its own, such as {% set %}, is not part of it, nor
        # an expression after other lines of the value, which may generate
        # variables of its own.
        if continues and line[:1] in ("{", "}", "]") and (
                depth or j == last) and (
                depth or change or line.startswith(("}", "]")) or
                (line.startswith("{{") and j == i + 1)):
            depth += change
            if depth < 0:
                # Ends a block around the variable.
                break
            j += 1
            last = j
            if not depth:
                end = j
        elif line[:1].isalpha() or line[:1] == "_":
            # The next variable. A block still open here is around it.
            break
        elif not line.strip() or line.startswith("#"):
            j += 1
        elif line[:1] in (" ", "\t", "-"):
            j += 1
            last = j
            if not depth:
                end = j
        else:
            break
    return end


def top_level_spans(text):
    """Map each top-level YAML key to its comment lines and its text.

    Works on text, so it can be used for templated files that are not valid
    YAML as a whole, such as kolla/globals.yml.
    """
    lines = text.splitlines(keepends=True)
    spans = {}
    i = 0
    while i < len(lines):
        line = lines[i]
        if line[:1].isalpha() or line[:1] == "_":
            key = line.split(":", 1)[0].strip()
            j = _value_end(lines, i)
            # Comments above the {% if %} or {% raw %} lines that open
            # directly above it are its too, as they move with it.
            tags = i
            while tags > 0 and (JINJA_IF.match(lines[tags - 1]) or
                                JINJA_RAW.match(lines[tags - 1])):
                tags -= 1
            k = tags
            while k > 0 and lines[k - 1].startswith("#"):
                k -= 1
            body = "".join(lines[i:j]).rstrip() + "\n"
            spans[key] = ("".join(lines[k:tags]), body)
            i = j
        else:
            i += 1
    return spans


def section_headings(text, ini=False):
    """Map top-level YAML keys to the section heading above them.

    A heading is a block of comment lines with blank lines between it and
    the comments of the first key below it, and a blank line or the start of
    the document above it.

    :param ini: map INI section names, such as inventory groups, instead.
    """
    lines = text.splitlines(keepends=True)
    headings = {}
    for i, line in enumerate(lines):
        if ini:
            match = re.match(r"\[(.+)\]\s*$", line)
            if not match:
                continue
            key = match.group(1)
        elif line[:1].isalpha() or line[:1] == "_":
            key = line.split(":", 1)[0].strip()
        else:
            continue
        k = i
        while k > 0 and lines[k - 1].startswith("#"):
            k -= 1
        b = k
        while b > 0 and not lines[b - 1].strip():
            b -= 1
        e = b
        while e > 0 and lines[e - 1].startswith("#"):
            e -= 1
        if b == k or e == b or (e > 0 and lines[e - 1].strip() not in
                                ("", "---")):
            continue
        headings[key] = "".join(lines[e:b])
    return headings


def graph_group_hosts(graph):
    """Map each group to all of its hosts, from ansible-inventory --graph."""
    hosts, stack = {}, []
    for line in graph.splitlines():
        name = line.rsplit("|--", 1)[-1]
        if not name.strip():
            continue
        depth = len(line) - len(name)
        while stack and stack[-1][0] >= depth:
            stack.pop()
        if name.startswith("@"):
            group = name[1:].rstrip(":")
            hosts.setdefault(group, set())
            stack.append((depth, group))
        else:
            for _, group in stack:
                hosts[group].add(name.strip())
    return hosts


def split_jinja_blocks(text):
    """Split an INI file into the lines outside Jinja blocks and the blocks.

    The blocks are given by what they control: their tags, and each option
    in them with its section, which may be started outside the block.
    Comments, blank lines and where the section headers are do not count,
    so moving a header out of a block leaves its blocks the same.

    :returns: the text outside blocks, and a list of the blocks' tags and
        (section, option line) pairs.
    """
    outside, blocks, depth = [], [], 0
    section, conditional_section = None, False
    for line in text.splitlines(keepends=True):
        if line.count("{%") != line.count("%}"):
            raise ValueError("has a Jinja tag split over lines")
        start = len(JINJA_BLOCK_START.findall(line))
        end = len(JINJA_BLOCK_END.findall(line))
        stripped = line.strip()
        header = stripped.startswith("[") and stripped.endswith("]")
        option = stripped and not header and not stripped.startswith(
            ("#", ";"))
        if depth or start:
            if header:
                section, conditional_section = stripped, True
            elif "{%" in line or "{#" in line or "#}" in line:
                blocks.append(stripped)
            elif option:
                if section is None:
                    raise ValueError("has an option in a Jinja block before "
                                     "any section")
                blocks.append((section, stripped))
        elif "{%" in line:
            raise ValueError("has a Jinja statement outside a block")
        else:
            if header:
                section, conditional_section = stripped, False
            elif option and conditional_section:
                # Its section depends on the block, but an environment's
                # file is not rendered with it.
                raise ValueError("has an option outside a Jinja block in a "
                                 "section that a block starts")
            outside.append(line)
        depth += start - end
        if depth < 0:
            raise ValueError("has an unmatched Jinja end tag")
    if depth:
        raise ValueError("has an unclosed Jinja block")
    return "".join(outside), blocks


JINJA_IF = re.compile(r"{%-?\s*if\b")
JINJA_RAW = re.compile(r"{%-?\s*raw\b")
JINJA_BRANCH = re.compile(r"{%-?\s*(?:elif|else)\b")


def jinja_conditions(text):
    """The {% if %} and {% raw %} lines around each top-level key.

    A key moves into an environment inside the same blocks, which the
    environment's file is rendered with: it is set there when it was set in
    the site's file, to the same value. Keys in other blocks, such as
    {% for %}, or after an {% elif %} or {% else %}, map to None, as they
    cannot.
    """
    conditions, stack = {}, []
    for line in text.splitlines():
        if line.count("{%") != line.count("%}"):
            raise ValueError("has a Jinja tag split over lines")
        if stack and (line[:1].isalpha() or line[:1] == "_"):
            key = line.split(":", 1)[0].strip()
            plain = all(tag for tag in stack)
            conditions[key] = list(stack) if plain else None
        starts = list(JINJA_BLOCK_START.finditer(line))
        ends = list(JINJA_BLOCK_END.finditer(line))
        if starts and ends and ends[0].start() < starts[-1].start():
            raise ValueError("closes a Jinja block and opens another on one "
                             "line: %s" % line.strip())
        change = len(starts) - len(ends)
        if stack and JINJA_BRANCH.match(line):
            stack[-1] = None
        if change > 0:
            # None for a block other than a plain {% if %}.
            stack += [line.strip() if change == 1 and (
                JINJA_IF.match(line) or JINJA_RAW.match(line))
                else None] * change
        elif change < 0:
            del stack[change:]
    return conditions


def wrap_in_conditions(body, conditions):
    """A key's text inside its blocks, from jinja_conditions."""
    ends = ["{% endraw %}\n" if JINJA_RAW.match(tag) else "{% endif %}\n"
            for tag in reversed(conditions)]
    return "".join(tag + "\n" for tag in conditions) + body + "".join(ends)


def _if_conditions(conditions):
    """The {% if %} lines from jinja_conditions.

    These make a key conditional. {% raw %} only changes its value.
    """
    if conditions is None:
        return None
    return [tag for tag in conditions if JINJA_IF.match(tag)]


def _moving_block_lines(text, keys):
    """Indexes of the tag lines of blocks that hold only the given keys.

    Such blocks move with the keys, so their lines are not changes outside
    the variables.
    """
    lines = text.splitlines()
    owned, stack = set(), []
    i = 0
    while i < len(lines):
        line = lines[i]
        if line[:1].isalpha() or line[:1] == "_":
            key = line.split(":", 1)[0].strip()
            for block in stack:
                block["keys"].add(key)
            i = _value_end(lines, i)
            continue
        if line.strip() and not line.startswith("#") and \
                line.strip() != "---":
            change = len(JINJA_BLOCK_START.findall(line)) - len(
                JINJA_BLOCK_END.findall(line))
            if change > 0 and (JINJA_IF.match(line) or JINJA_RAW.match(line)):
                stack += [{"start": i, "keys": set(), "other": False}
                          for _ in range(change)]
            elif change < 0 and stack:
                for _ in range(min(-change, len(stack))):
                    block = stack.pop()
                    if block["keys"] and block["keys"] <= set(keys) and \
                            not block["other"]:
                        owned.update((block["start"], i))
                    elif stack:
                        stack[-1]["other"] = True
            else:
                for block in stack:
                    block["other"] = True
        i += 1
    return owned


def nested_removals(old, new, path):
    """Keys removed from nested dicts, which a deep merge would restore.

    A value that became a dict cannot be merged into the old value either.
    """
    if isinstance(new, dict) and not isinstance(old, dict):
        return ["%s, which became a dict" % path]
    if not isinstance(old, dict) or not isinstance(new, dict):
        return []
    removed = []
    for key, value in old.items():
        if key not in new:
            removed.append("%s.%s" % (path, key))
        else:
            removed += nested_removals(value, new[key],
                                       "%s.%s" % (path, key))
    return removed


def comment_lines(text):
    """The comment lines of a file, stripped."""
    return frozenset(line.strip() for line in (text or "").splitlines()
                     if line.strip().startswith(("#", ";")))


def keep_comments(comments, base=None):
    """Comment lines to carry over with a variable or option.

    Commented-out variables and options, such as the base configuration's
    placeholders, are left out, unless the site added them.

    :param base: comment lines of the base file, from comment_lines(), or
        None to leave out every commented-out variable.
    """
    return "".join(
        line for line in comments.splitlines(True)
        if not line.startswith(MOVED_FROM) and not (
            COMMENTED_VARIABLE.match(line) and
            (base is None or line.strip() in base)))


def _equal(a, b):
    """Compare values as YAML does: 1, 1.0 and true all differ."""
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_equal(a[k], b[k]) for k in a)
    if isinstance(a, (list, tuple)):
        return len(a) == len(b) and all(map(_equal, a, b))
    return a == b


def _other_lines(text):
    """Lines of templated YAML outside the top-level variables.

    These are Jinja statements and expressions, such as {% if %} around
    variables, which cannot be moved with them.
    """
    return [line for _, line in _other_line_items(text)]


def _other_line_items(text):
    """The index and stripped text of each line from _other_lines."""
    lines = text.splitlines(keepends=True)
    other = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if line[:1].isalpha() or line[:1] == "_":
            i = _value_end(lines, i)
            continue
        if line.strip() and not line.startswith("#") and \
                line.strip() != "---":
            other.append((i, line.strip()))
        i += 1
    return other


# Jinja statements that define names a variable's value could use.
# A block scalar that keeps its trailing newlines, which would take in any
# blank line that follows it.
KEEP_CHOMPING = re.compile(r"[|>][1-9]?\+[1-9]?[ \t]*(#.*)?$", re.MULTILINE)
JINJA_DEFINITION = re.compile(
    r"{%-?\s*(?:set|with|macro)\s+([\w\s,]+?)\s*(?:=|\(|-?%})")


def _top_level_keys(text):
    lines = text.splitlines(keepends=True)
    keys = []
    i = 0
    while i < len(lines):
        if lines[i][:1].isalpha() or lines[i][:1] == "_":
            keys.append(lines[i].split(":", 1)[0].strip())
            i = _value_end(lines, i)
        else:
            i += 1
    return keys


def _jinja_names(text):
    """Names that Jinja statements outside the variables define."""
    names = set()
    for line in _other_lines(text):
        for match in JINJA_DEFINITION.finditer(line):
            names.update(n.strip() for n in match.group(1).split(","))
    return names - {""}


def _without_jinja_lines(text):
    """Text without Jinja lines at column 0, such as a {% for %} loop.

    Values with them are parsed only to compare their structure.
    """
    return "".join(line for line in text.splitlines(keepends=True)
                   if not line.startswith("{"))


def _span_value(spans, key):
    """Parse the text of one top-level variable on its own."""
    if key not in spans:
        raise ValueError("cannot separate variable %s" % key)
    try:
        data = _load_yaml(_without_jinja_lines(spans[key][1]))
    except yaml.YAMLError:
        raise ValueError("cannot separate variable %s" % key)
    if list(data) != [key]:
        raise ValueError("cannot separate variable %s" % key)
    return data[key]


def yaml_changes(old_text, new_text, deep_merged=False):
    """Return top-level keys added or changed, and keys removed.

    Each changed variable must be separable from the text of new_text, so
    that it can be moved with its comments.

    :param deep_merged: whether Kayobe deep merges dicts in this file, as
        for kolla/globals.yml, so that a key removed from a nested dict
        cannot be removed from an environment.
    """
    old_spans = top_level_spans(old_text or "")
    new_spans = top_level_spans(new_text)
    try:
        old, new = _load_yaml(old_text), _load_yaml(new_text)
    except (ValueError, yaml.YAMLError):
        # Templated files are not valid YAML as a whole: compare the text of
        # each top-level variable instead, and parse each changed variable
        # on its own. A variable inside a Jinja block is conditional, and
        # cannot be moved without its condition.
        for text in (old_text or "", new_text):
            keys = _top_level_keys(text)
            repeated = sorted({k for k in keys if keys.count(k) > 1})
            if repeated:
                raise ValueError("sets %s more than once" %
                                 ", ".join(repeated))
        names = _jinja_names(new_text)
        old = {k: v[1] for k, v in old_spans.items()}
        new = {k: v[1] for k, v in new_spans.items()}
        changed = [k for k in new if old.get(k) != new[k]]
        conditions = jinja_conditions(new_text)
        old_conditions = jinja_conditions(old_text or "")
        for key in new:
            if key in old and key not in changed and (
                    conditions.get(key, []) != old_conditions.get(key, [])):
                # Moved into or out of a block, with the same text.
                changed.append(key)
        for key in changed:
            new_ifs = _if_conditions(conditions.get(key, []))
            old_ifs = _if_conditions(old_conditions.get(key, []))
            if key in old and new_ifs and new_ifs != old_ifs:
                # The base file is still rendered with the baseline's
                # conditions, and would set it where the site's does not.
                if old_ifs:
                    raise ValueError(
                        "the site changed the condition of %s from %s to "
                        "%s, but the base file is still rendered with the "
                        "baseline's: make this change in the baseline "
                        "itself" % (key, " ".join(old_ifs),
                                    " ".join(new_ifs)))
                raise ValueError("variable %s was moved into a Jinja block"
                                 % key)
            if key in conditions and conditions[key] is None:
                raise ValueError("variable %s is inside a Jinja block other "
                                 "than {%% if %%}, or after {%% else %%}"
                                 % key)
            # Its conditions are moved with it too.
            text = new_spans[key][1] + "".join(conditions.get(key) or [])
            used = [n for n in names
                    if re.search(r"\b%s\b" % re.escape(n), text)]
            if used:
                raise ValueError("variable %s uses %s, which the file defines"
                                 % (key, ", ".join(sorted(used))))
        # Blocks the site added around only moving variables move with
        # them.
        moving = _moving_block_lines(new_text, changed)
        old_other = _other_lines(old_text or "")
        new_items = _other_line_items(new_text)
        new_other = [line for _, line in new_items]
        matcher = difflib.SequenceMatcher(a=old_other, b=new_other,
                                          autojunk=False)
        lines = []
        for op, a1, a2, b1, b2 in matcher.get_opcodes():
            if op == "equal" or op == "insert" and all(
                    i in moving for i, _ in new_items[b1:b2]):
                continue
            lines += ["- " + line for line in old_other[a1:a2]]
            lines += ["+ " + line for line in new_other[b1:b2]]
        if lines:
            raise ValueError("the site changed lines outside the variables, "
                             "such as Jinja statements: %s" %
                             " / ".join(lines))
        old_values = {k: _span_value(old_spans, k) for k in changed
                      if k in old}
        new_values = {k: _span_value(new_spans, k) for k in changed}
        removed = [k for k in old if k not in new]
    else:
        changed = [k for k in new
                   if k not in old or not _equal(old[k], new[k])]
        removed = [k for k in old if k not in new]
        for key in changed:
            if not _equal(_span_value(new_spans, key), new[key]):
                raise ValueError("cannot separate variable %s" % key)
        old_values, new_values = old, new
    if deep_merged:
        for key in changed:
            if key in old_values:
                removed += nested_removals(old_values[key], new_values[key],
                                           key)
    return changed, removed


def _parse_ini(text):
    # Treat DEFAULT as a section like any other, so that an option is
    # compared only with the same option in the same section.
    parser = configparser.RawConfigParser(strict=False, interpolation=None,
                                          default_section="\0")
    parser.optionxform = str
    parser.read_string(text)
    return parser


def _ini_items(parser, section):
    if not parser.has_section(section):
        return {}
    return dict(parser.items(section, raw=True))


def vars_entity(name):
    """The group or host that a group_vars or host_vars entry is for.

    Only a YAML extension is removed: host names may contain dots.
    """
    root, ext = os.path.splitext(name)
    return root if ext in YAML_SUFFIXES else name


def _repeated_options(text):
    seen, repeated = set(), []
    for option in ini_option_list(text):
        if option in seen:
            repeated.append("[%s] %s" % option)
        seen.add(option)
    return repeated


def ini_changes(old_text, new_text):
    """Return options added by section, and changes that cannot be moved.

    Kayobe's default strategy for INI files concatenates the base
    configuration's file and the environments'. An added option can move
    into an environment, but a changed one cannot: both values would reach
    the service, and a multi-valued option keeps both. For the same reason,
    files that repeat an option are left alone.
    """
    in_blocks = set()
    if "{%" in old_text + new_text:
        # Options outside Jinja blocks can move, if the blocks are as in the
        # baseline: an environment's file is not rendered with them.
        old_text, old_blocks = split_jinja_blocks(old_text)
        new_text, new_blocks = split_jinja_blocks(new_text)
        if old_blocks != new_blocks:
            raise ValueError("changes inside Jinja blocks")
        in_blocks = {(entry[0].strip("[]"),
                      re.split(r"[=:]", entry[1], 1)[0].strip())
                     for entry in new_blocks if isinstance(entry, tuple)}
    repeated = _repeated_options(old_text) + _repeated_options(new_text)
    if repeated:
        raise ValueError("repeats %s, which may be a multi-valued option" %
                         ", ".join(sorted(set(repeated))))
    old, new = _parse_ini(old_text), _parse_ini(new_text)
    changed, problems = {}, []
    for section in new.sections():
        old_items = _ini_items(old, section)
        for key, value in _ini_items(new, section).items():
            if key not in old_items:
                changed.setdefault(section, {})[key] = value
            elif old_items[key] != value:
                problems.append("changed [%s] %s, which an environment can "
                                "only add to" % (section, key))
    # Both would reach the service, in a different order.
    problems += ["added [%s] %s, which a Jinja block sets too" %
                 (section, key)
                 for section, options in changed.items()
                 for key in options if (section, key) in in_blocks]
    problems += ["removed [%s] %s" % (section, key)
                 for section in old.sections()
                 for key in _ini_items(old, section)
                 if not new.has_option(section, key)]
    return changed, problems


def ini_option_list(text):
    """The (section, option) of each option line, in order."""
    return [option for option, _ in _ini_option_lines(text)]


def ini_option_text(text):
    """Map (section, option) to its comment lines and its text."""
    return dict(_ini_option_lines(text))


def _ini_option_lines(text):
    """Yield (section, option) and its comment lines and its text."""
    section = "DEFAULT"
    comments = []
    lines = text.splitlines(keepends=True)
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        header = re.match(r"\[(?P<header>.+)\]", stripped)
        if header:
            # As configparser reads it, ignoring anything after it.
            section, comments = header.group("header"), []
        elif stripped.startswith(("#", ";")):
            comments.append(line)
        elif not stripped:
            comments = []
        elif not line[:1].isspace():
            key = re.split(r"\s*[=:]", stripped, maxsplit=1)[0]
            j = i + 1
            while j < len(lines) and lines[j][:1].isspace() and \
                    lines[j].strip():
                j += 1
            k = j
            while k < len(lines) and not lines[k].strip():
                k += 1
            if k > j and k < len(lines) and lines[k][:1].isspace():
                raise ValueError("the value of [%s] %s continues after a "
                                 "blank line" % (section, key))
            yield (section, key), ("".join(comments), "".join(lines[i:j]))
            comments = []
            i = j
            continue
        else:
            raise ValueError("[%s] has an indented line that does not "
                             "continue an option: %s" % (section, stripped))
        i += 1


# An Ansible INI inventory section header, which may have a comment after it.
INVENTORY_SECTION = re.compile(r"^\[([^:\]\s]+(?::\w+)?)\]\s*(?:[#;].*)?$")


def parse_inventory(text):
    """Parse an Ansible INI inventory.

    Returns a dict mapping each section, such as "compute",
    "compute:children" or "compute:vars", to its header comments and an
    ordered dict of entries. Each entry maps a host, child group or variable
    name to its comment lines and its text. Hosts before any section are in
    "ungrouped", as Ansible treats them.
    """
    sections = {"ungrouped": {"comments": "", "entries": {}}}
    section = "ungrouped"
    comments = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            comments = []
        elif stripped.startswith(("#", ";")):
            comments.append(line + "\n")
        elif INVENTORY_SECTION.match(stripped):
            section = INVENTORY_SECTION.match(stripped).group(1)
            sections.setdefault(section, {"comments": "".join(comments),
                                          "entries": {}})
            comments = []
        else:
            if section.endswith(":vars"):
                key = stripped.split("=", 1)[0].strip()
            else:
                key = stripped.split()[0]
            if key in sections[section]["entries"]:
                raise ValueError("lists [%s] %s more than once" %
                                 (section, key))
            sections[section]["entries"][key] = ("".join(comments), stripped)
            comments = []
    return sections


def _host_line_tokens(line):
    """Split a host line as Ansible does, keeping each token's text.

    Ansible splits it with shlex, so quotes group and an unquoted # starts a
    comment, even within a word.

    :returns: a list of the text of each token, and the index at which the
        line's comment, if any, starts.
    """
    tokens, token, quote = [], None, None
    for i, char in enumerate(line):
        if quote:
            token += char
            if char == quote:
                quote = None
        elif char == "#":
            break
        elif char.isspace():
            if token is not None:
                tokens.append(token)
                token = None
        else:
            token = (token or "") + char
            if char in "'\"":
                quote = char
    else:
        i = len(line)
    if quote:
        raise ValueError("has an unclosed quote in: %s" % line.strip())
    if token is not None:
        tokens.append(token)
    return tokens, i


def _inline_variables(line):
    """Map the names of the inline variables on a host line to their text."""
    return {item.split("=", 1)[0]: item
            for item in _host_line_tokens(line)[0][1:]}


def _host_section(section):
    return ":" not in section


def _extend_host_lines(text, extend):
    """Add inline variables to host lines in an INI inventory.

    :param extend: a dict mapping (section, host) to the text of the
        variables to add to the line for host in section.
    """
    out = []
    section = "ungrouped"
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        match = INVENTORY_SECTION.match(stripped)
        if match:
            section = match.group(1)
        elif stripped and not stripped.startswith(("#", ";")) and \
                (section, stripped.split()[0]) in extend:
            missing = extend.pop((section, stripped.split()[0]))
            body = line.rstrip("\r\n")
            # Before any comment, which Ansible reads from an unquoted #.
            end = len(body[:_host_line_tokens(body)[1]].rstrip())
            line = "%s %s%s%s" % (body[:end], " ".join(missing), body[end:],
                                  line[len(body):])
        out.append(line)
    return "".join(out)


def _host_variables(sections, host):
    """A host's inline variables, in any group of an inventory.

    :returns: a dict mapping each name to the set of its texts.
    """
    found = {}
    for section, info in sections.items():
        if _host_section(section) and host in info["entries"]:
            for name, text in _inline_variables(
                    info["entries"][host][1]).items():
                found.setdefault(name, set()).add(text)
    return found


def _clashing_variables(line, sections, host):
    """Inline variables on line that sections set differently for host."""
    elsewhere = _host_variables(sections, host)
    return [name for name, text in _inline_variables(line).items()
            if elsewhere.get(name, {text}) != {text}]


def is_yaml_inventory(text):
    """Whether an inventory file is YAML rather than INI."""
    try:
        return isinstance(yaml.safe_load(text or ""), dict)
    except yaml.YAMLError:
        return False


def inventory_format(path, text):
    """How Ansible reads a file in an inventory directory, by default.

    :returns: "ignored", for a file with an extension Ansible ignores,
        "yaml", "toml" or "ini".
    """
    from ansible import constants
    if os.path.basename(path).endswith(
            tuple(constants.INVENTORY_IGNORE_EXTS)):
        return "ignored"
    ext = os.path.splitext(path)[1]
    if ext in (".yml", ".yaml", ".json") or (
            not ext and is_yaml_inventory(text)):
        return "yaml"
    if ext == ".toml":
        return "toml"
    # The INI plugin reads any other file, such as hosts.example.
    return "ini"


def inventory_changes(old_text, new_text):
    """Return inventory entries added or changed, and those that cannot move.

    Ansible combines inventory sources: group members and children are
    merged, and for variables the later source wins. So entries the site
    added, changed group variables, and host lines with added or changed
    inline variables can move into a later inventory. Removed entries, and
    host lines that lost inline variables, cannot.

    :returns: a dict mapping section to the keys of its added or changed
        entries, in the order of new_text, including new sections with no
        entries; and a list of the changes that cannot be moved, such as
        removed entries.
    """
    for text in (old_text, new_text):
        if is_yaml_inventory(text):
            raise ValueError("YAML inventory")
    old, new = parse_inventory(old_text), parse_inventory(new_text)
    changed, removed = {}, []
    for section, info in new.items():
        old_entries = old.get(section, {"entries": {}})["entries"]
        keys = []
        for key, (_, line) in info["entries"].items():
            if key not in old_entries:
                keys.append(key)
            elif old_entries[key][1] != line:
                if section.endswith(":vars"):
                    keys.append(key)
                elif set(_inline_variables(old_entries[key][1])) - \
                        set(_inline_variables(line)):
                    removed.append("removed inline variables from [%s] %s"
                                   % (section, key))
                else:
                    keys.append(key)
        if not section.endswith(":vars"):
            kept = [key for key in info["entries"] if key in old_entries]
            if kept != [key for key in old_entries
                        if key in info["entries"]]:
                removed.append("reordered [%s]" % section)
        if _host_section(section):
            # An environment's hosts come after the base configuration's,
            # and plays may use the first host of a group.
            hosts = list(info["entries"])
            for key in keys:
                if key not in old_entries and any(
                        other in old_entries
                        for other in hosts[hosts.index(key) + 1:]):
                    removed.append("added %s before hosts in the baseline "
                                   "in [%s], and moving it would change "
                                   "their order" % (key, section))
        if keys or (section not in old and section != "ungrouped"):
            changed[section] = keys
    for section, info in old.items():
        new_entries = new.get(section, {"entries": {}})["entries"]
        removed += ["removed [%s] %s" % (section, key)
                    for key in info["entries"] if key not in new_entries]
    return changed, removed


def shared_environment_name(environments):
    """Name a shared environment after the environments' common prefix.

    Names are compared word by word, split at "-" or "_", so mycloud-dev and
    mycloud-devel give mycloud-shared rather than mycloud-dev-shared. With
    no common prefix, the name is site-shared.
    """
    words = [re.split(r"([-_])", env) for env in environments]
    if len(words) < 2:
        return DEFAULT_SHARED_ENVIRONMENT
    common = []
    for parts in zip(*words):
        if len(set(parts)) != 1:
            break
        common.append(parts[0])
    while common and common[-1] in ("-", "_"):
        common.pop()
    if not common:
        return DEFAULT_SHARED_ENVIRONMENT
    # Use the separator that follows the prefix in the first name.
    sep = words[0][len(common)] if len(words[0]) > len(common) else "-"
    return "".join(common) + sep + SHARED_SUFFIX


class _Migration(object):

    def __init__(self, config_path, baseline, environment=None,
                 vault_password=None, site_environments=None,
                 dry_run=False):
        self.root = self._git_root(config_path)
        prefix = os.path.relpath(os.path.realpath(config_path), self.root)
        # Git paths of the configuration, and its environments, with no
        # leading "./" when the configuration is the repository root.
        self.prefix = "" if prefix == "." else prefix + "/"
        self.pathspec = prefix
        self.envs = self.prefix + "environments"
        self.originals = {}
        # Reads of committed files, which do not change during a run.
        self.cache = {}
        self.vault_password = vault_password
        self.baseline = baseline
        self.environment = environment
        self.site_environments = site_environments
        # With one site environment, the configuration moves into it.
        self.implicit_target = (environment is None and site_environments
                                is not None and len(site_environments) == 1)
        if self.implicit_target:
            self.environment = site_environments[0]
        elif environment and environment in (site_environments or []):
            # The shared environment is the site environments' dependency.
            raise exception.Error(
                "--shared-environment %s is also given as a site environment: "
                "it names the environment that the site environments depend "
                "on" % environment)
        self.dry_run = dry_run

    @staticmethod
    def _git_root(config_path):
        try:
            out = subprocess.run(
                ["git", "-C", config_path, "rev-parse", "--show-toplevel"],
                check=True, capture_output=True,
                encoding=sys.getfilesystemencoding(), errors="surrogateescape")
        except (OSError, subprocess.CalledProcessError) as e:
            raise exception.Error("Kayobe configuration %s is not in a git "
                                  "repository: %s" % (config_path, e))
        return os.path.realpath(out.stdout.strip())

    def _git(self, *args, check=True):
        try:
            # Decoded as os.fsdecode() does, so that paths, which git gives as
            # bytes, are the same files whatever the locale.
            return subprocess.run(["git", *args], cwd=self.root, check=check,
                                  capture_output=True,
                                  encoding=sys.getfilesystemencoding(),
                                  errors="surrogateescape").stdout
        except subprocess.CalledProcessError as e:
            raise exception.Error("git %s failed: %s" %
                                  (" ".join(args), e.stderr.strip()))

    def _show(self, ref, path):
        """Contents of a file at ref, as bytes, or None if it is absent."""
        def compute():
            out = subprocess.run(["git", "show", "%s:%s" % (ref, path)],
                                 cwd=self.root, capture_output=True)
            return out.stdout if out.returncode == 0 else None
        return self._cached(("show", ref, path), compute)

    def _show_text(self, ref, path):
        data = self._show(ref, path)
        return data.decode() if data is not None else None

    def _path(self, path):
        return os.path.join(self.root, path)

    def _exists(self, path):
        return os.path.lexists(self._path(path))

    def _cached(self, key, compute):
        """The result of compute, computed once per run for key."""
        if key not in self.cache:
            self.cache[key] = compute()
        return self.cache[key]

    def _ls_tree(self, *paths, ref="HEAD", recursive=True):
        """List (mode, path) at ref, with paths as they are, not quoted."""
        def compute():
            args = ["--literal-pathspecs", "ls-tree", "-z"]
            if recursive:
                args.append("-r")
            out = self._git(*args, ref, "--", *paths)
            return tuple((line.split(" ", 1)[0], line.split("\t", 1)[1])
                         for line in out.split("\0") if line)
        return list(self._cached(("ls-tree", paths, ref, recursive),
                                 compute))

    def _ls(self, *paths, recursive=True):
        """Paths of the files under paths at HEAD."""
        return [path for _, path in self._ls_tree(*paths,
                                                  recursive=recursive)]

    def _vars_files(self, *paths):
        return list(self._cached(("vars-files", paths),
                                 lambda: tuple(self._list_vars_files(paths))))

    def _source_variables(self, source):
        """Variables of a file from _vars_files, read once per run."""
        return self._cached(("variables", source), lambda: self._variables(
            self._source_text(source)))

    def _list_vars_files(self, paths):
        """List the files under paths at HEAD, through directory symlinks.

        A symlink to a directory, such as a group's group_vars, is read
        through, as Ansible reads it.

        :returns: a list of (path, source): the path as Ansible sees it, and
            the path to read it from, which is absolute if it is outside the
            repository.
        """
        files = []
        for mode, path in self._ls_tree(*paths):
            linked = None
            if mode == SYMLINK_MODE:
                linked = self._link_target(path)
            if linked is None:
                files.append((path, path))
            elif os.path.isabs(linked) or linked.startswith(".."):
                top = os.path.join(self.root, linked)
                if not os.path.isdir(top):
                    files.append((path, path))
                    continue
                for dirpath, dirnames, names in os.walk(top):
                    dirnames.sort()
                    for name in sorted(names):
                        full = os.path.join(dirpath, name)
                        files.append(
                            (path + "/" + os.path.relpath(full, top), full))
            elif self._mode("HEAD", linked) == "040000":
                files += [(path + other[len(linked):], other)
                          for other in self._ls(linked + "/")]
            else:
                files.append((path, path))
        return files

    def _source_text(self, source):
        """Text of a file from _vars_files, decrypted."""
        if os.path.isabs(source):
            try:
                with open(source, encoding="utf-8") as f:
                    return self._decrypt(f.read(), source)
            except OSError as e:
                raise ValueError("%s cannot be read: %s" % (source, e))
        return self._head_text(source)

    def _link_target(self, path):
        """Where a symlink at HEAD points, relative to the repository."""
        return os.path.normpath(os.path.join(
            os.path.dirname(path), self._show_text("HEAD", path)))

    def _mode(self, ref, path):
        found = self._ls_tree(path, ref=ref, recursive=False)
        return found[0][0] if found else None

    def _read(self, path):
        with open(self._path(path), encoding="utf-8") as f:
            return f.read()

    def _write(self, path, data):
        self._remember(path)
        os.makedirs(os.path.dirname(self._path(path)), exist_ok=True)
        if isinstance(data, str):
            data = data.encode()
        with open(self._path(path), "wb") as f:
            f.write(data)

    def _check_writable(self, path):
        """Refuse to write outside the environments this may change.

        Only files in the target environment, and the .kayobe-environment
        files of site environments, are written, through no symlink to
        elsewhere. Never a file in an environment from the baseline. Base
        configuration files are only restored or removed.
        """
        roots = [self.target_root] + [os.path.dirname(environment_file)
                                      for environment_file in
                                      self.dependency_files]
        real = os.path.realpath(os.path.dirname(self._path(path)))
        if self.report.target_environment in self.baseline_envs or not (
                path.startswith(self.target_root + "/") or
                path in self.dependency_files) or not any(
                real == os.path.realpath(self._path(root)) or
                real.startswith(os.path.realpath(self._path(root)) + os.sep)
                for root in roots):
            raise exception.Error("Refusing to write %s, which is not in %s "
                                  "or a site environment's .kayobe-"
                                  "environment" % (path, self.target_root))

    def _remember(self, path):
        """Keep a file's contents before its first change, for roll back."""
        self._check_writable(path)
        if path not in self.originals:
            self.originals[path] = None
            if os.path.lexists(self._path(path)):
                with open(self._path(path), "rb") as f:
                    self.originals[path] = f.read()

    def _env_entries(self, ref):
        """Map each environment at ref to its mode: a tree or a symlink."""
        return dict(self._cached(("environments", ref),
                                 lambda: self._list_env_entries(ref)))

    def _list_env_entries(self, ref):
        out = self._git("ls-tree", "-z", "%s:%s" % (ref, self.envs),
                        check=False)
        entries = {}
        for line in out.split("\0"):
            if line:
                mode, name = line.split(" ", 1)[0], line.split("\t", 1)[1]
                if mode in ("040000", SYMLINK_MODE):
                    entries[name] = mode
        return entries

    def _env_dirs(self, ref):
        return set(self._env_entries(ref))

    def _existing(self, target):
        """Text of a target file to append to, or None if it is absent.

        A symlink or an encrypted file cannot be appended to.
        """
        self._check_target_path(target)
        if os.path.islink(self._path(target)):
            raise ValueError("%s is a symlink" % target)
        if not self._exists(target):
            return None
        if os.path.isdir(self._path(target)):
            raise ValueError("%s is a directory" % target)
        text = self._read(target)
        if text.startswith("$ANSIBLE_VAULT"):
            raise ValueError("%s is encrypted with Ansible Vault" % target)
        return text

    def _check_target_path(self, target):
        """Refuse a target in a directory reached through a symlink."""
        parent = os.path.dirname(target)
        while parent and parent != os.path.dirname(self.target_root):
            if os.path.islink(self._path(parent)):
                raise ValueError("%s is a symlink, so %s may not be in the "
                                 "environment" % (parent, target))
            parent = os.path.dirname(parent)

    def _dropped(self, label, what, target):
        self.report.notes.append(
            "%s: %s is already set in %s, which took precedence: dropped" %
            (label, what, target))

    @staticmethod
    def _scope(rel):
        """Files whose variables override each other in sorted order.

        Kayobe loads the base configuration's variable files, then each
        environment's, in sorted order. Ansible does the same for the
        group_vars and host_vars of one group or host in an inventory.

        :returns: a function telling whether a path relative to the
            configuration or an environment is in the same scope as rel,
            or None if rel is not one of several such files.
        """
        if "/" not in rel:
            return lambda other: "/" not in other and \
                other.endswith(YAML_SUFFIXES)
        parts = rel.split("/")
        if parts[0] == "inventory" and len(parts) > 2 and \
                parts[1] in ("group_vars", "host_vars"):
            entity = vars_entity(parts[2]) if len(parts) == 3 else parts[2]
            return lambda other: other.split("/")[:2] == parts[:2] and \
                len(other.split("/")) > 2 and \
                vars_entity(other.split("/")[2]) == entity
        return None

    def _decrypt(self, text, path):
        """Decrypt a file encrypted with Ansible Vault."""
        if not text.startswith("$ANSIBLE_VAULT"):
            return text
        if not self.vault_password:
            raise ValueError("%s is encrypted with Ansible Vault: give the "
                             "vault password to read it" % path)
        from ansible.errors import AnsibleError
        from ansible.parsing.vault import VaultLib
        from ansible.parsing.vault import VaultSecret
        vault = VaultLib([("default",
                           VaultSecret(self.vault_password.encode()))])
        try:
            return vault.decrypt(text).decode()
        except AnsibleError as e:
            raise ValueError("%s could not be decrypted: %s" % (path, e))

    def _head_text(self, path, decrypt=True):
        """Contents of a file at HEAD, following symlinks, decrypted."""
        seen = set()
        while self._mode("HEAD", path) == SYMLINK_MODE:
            if path in seen:
                raise ValueError("%s is a symlink loop" % path)
            seen.add(path)
            linked = self._link_target(path)
            if os.path.isabs(linked) or linked.startswith(".."):
                # Outside the repository, so this migration does not
                # change it.
                try:
                    with open(os.path.join(self.root, linked),
                              encoding="utf-8") as f:
                        text = f.read()
                except OSError as e:
                    raise ValueError("%s cannot be read: %s" % (path, e))
                return self._decrypt(text, path) if decrypt else text
            path = linked
        mode = self._mode("HEAD", path)
        if mode is None:
            raise ValueError("%s is a broken symlink" % path)
        if mode == "040000":
            raise ValueError("%s is a directory, through a symlink" % path)
        text = self._show_text("HEAD", path)
        return self._decrypt(text, path) if decrypt else text

    def _variables(self, text):
        """Variables a file sets, but not its dummy variable."""
        try:
            variables = _load_yaml(text)
        except (ValueError, yaml.YAMLError):
            variables = {k: v[1] for k, v in top_level_spans(text).items()}
        if isinstance(variables, dict):
            variables.pop(DUMMY_VARIABLE, None)
        return variables

    def _overridden(self, rel, keys):
        """Keys that a later base file also sets.

        Now the later file's value is used. Once moved, a variable is set
        from the environment, which overrides every base file, so the value
        would change unless the later file's value moved too. That is not
        known until the later file is handled, so these keys are not moved.
        """
        overridden = self._group_clashes(rel, keys)
        in_scope = self._scope(rel)
        if not in_scope:
            return overridden
        for path, source in self._vars_files(self.pathspec):
            other = path[len(self.prefix):]
            # Ansible walks directories in sorted order, depth first.
            if other.split("/") <= rel.split("/") or not in_scope(other):
                continue
            site = self._source_variables(source)
            overridden += ["%s (set in %s)" % (key, path) for key in keys
                           if key in site]
        return overridden

    def _find_group_hosts(self, site_envs):
        """Map each group to its hosts, in any site environment.

        Uses ansible-inventory --graph, which does not read variables, so
        needs no vault password. Returns None if an inventory cannot be
        loaded.
        """
        command = os.path.join(os.path.dirname(sys.executable),
                               "ansible-inventory")
        if not os.path.exists(command):
            command = shutil.which("ansible-inventory")
        # Fail, rather than give an empty inventory, if a source is bad.
        env = dict(os.environ, ANSIBLE_INVENTORY_UNPARSED_FAILED="true",
                   ANSIBLE_INVENTORY_ANY_UNPARSED_IS_FAILED="true")
        hosts = {}
        for site_env in site_envs:
            args = [command, "--graph", "-i",
                    self._path(self.prefix + "inventory")]
            for name in utils.EnvironmentFinder(
                    self._path(self.prefix), site_env).ordered():
                path = self._path("%s/%s/inventory" % (self.envs, name))
                if os.path.isdir(path):
                    args += ["-i", path]
            try:
                out = subprocess.run(
                    args, cwd=self.root, env=env, check=True,
                    capture_output=True, encoding="utf-8",
                    errors="replace").stdout
            except (OSError, TypeError, subprocess.CalledProcessError) as e:
                self.report.notes.append(
                    "The inventory could not be loaded (%s), so group "
                    "variables that another group sets are not moved, in "
                    "case a host is in both groups" % (
                        getattr(e, "stderr", None) or e))
                return None
            for group, members in graph_group_hosts(out).items():
                hosts.setdefault(group, set()).update(members)
        return hosts

    def _group_clashes(self, rel, keys):
        """Keys that another group's group_vars also set.

        Ansible combines group_vars one inventory source at a time, so a
        group's variable in a later source, such as an environment's
        inventory, overrides those of every group in earlier ones, however
        deep. Variables of the all group are combined separately, below the
        others, so do not clash.
        """
        parts = rel.split("/")
        if parts[:2] != ["inventory", "group_vars"] or len(parts) < 3:
            return []
        group = vars_entity(parts[2]) if len(parts) == 3 else parts[2]
        if group == "all":
            return []
        clashes = []
        for top in (self.prefix + "inventory/group_vars/",
                    self.target_root + "/inventory/group_vars/"):
            for path, source in self._vars_files(top):
                other = vars_entity(path[len(top):].split("/")[0])
                if other in (group, "all"):
                    continue
                if self.group_hosts is not None and not (
                        self.group_hosts.get(group, set()) &
                        self.group_hosts.get(other, set())):
                    continue  # No host is in both groups.
                found = set(keys) & set(self._source_variables(source))
                clashes += ["%s (set for group %s in %s, which an "
                            "environment's group_vars would override)" %
                            (key, other, path) for key in sorted(found)]
        return clashes

    def _environment_sets(self, target, keys):
        """Keys that a file in the target environment's scope sets.

        Those took precedence over the base configuration. The files are
        read as committed, not as this migration has changed them.
        """
        rel = target[len(self.target_root) + 1:]
        in_scope = self._scope(rel) or (lambda other: other == rel)
        found = set()
        for path, source in self._vars_files(self.target_root):
            if in_scope(path[len(self.target_root) + 1:]):
                found |= set(keys) & set(
                    self._source_variables(source))
        return found

    def _site_headings(self, site_text, existing_text, ini=False):
        """Section headings the site added, by the key or section below.

        They move with the first key or section below them, unless the
        target already has them.
        """
        return {key: heading for key, heading in
                section_headings(site_text, ini).items()
                if comment_lines(heading) - self.base_comments and
                heading not in (existing_text or "")}

    def _append_yaml_variables(self, target, site_text, keys, label,
                               deep_merged=False):
        """Append keys from site_text, with comments, to target.

        Keys that the target environment already sets are dropped: its value
        took precedence over the base configuration. Where dicts are deep
        merged, both values took effect, so that cannot be done.
        """
        existing_text = self._existing(target)
        existing = self._environment_sets(target, keys)
        spans = top_level_spans(site_text)
        try:
            conditions = jinja_conditions(site_text)
        except ValueError:
            conditions = {}
        headings = self._site_headings(site_text, existing_text)
        out, written = [], []
        for key in keys:
            if key in existing:
                if deep_merged and isinstance(_span_value(spans, key), dict):
                    raise ValueError(
                        "%s is a dict, which Kayobe merges with the one in "
                        "%s" % (key, self.target_root))
                self._dropped(label, key, self.target_root)
                continue
            comments, body = spans[key]
            out.append(headings.get(key, "") +
                       keep_comments(comments, self.base_comments) +
                       wrap_in_conditions(body, conditions.get(key) or []))
            written.append(key)
        if out:
            text = existing_text or "---\n"
            if not text.endswith("\n"):
                text += "\n"
            # A document end marker would leave the moved variables outside
            # the document.
            text = re.sub(r"^\.\.\.[ \t]*(#.*)?\n(\s*\n)*\Z", "", text,
                          flags=re.MULTILINE)
            # Blank lines between variables, unless one would become part of
            # a value.
            blank = "" if KEEP_CHOMPING.search(text + "".join(out)) else "\n"
            if existing_text:
                text += blank
            text += "%s%s\n%s" % (MOVED_FROM, label, blank.join(out))
            try:
                result = _load_yaml(_without_jinja_lines(text))
            except (ValueError, yaml.YAMLError) as e:
                try:
                    _load_yaml(existing_text or "")
                except (ValueError, yaml.YAMLError):
                    # Templated: each span was checked on its own.
                    result = None
                else:
                    raise ValueError("adding the moved variables to %s "
                                     "would not parse: %s" % (target, e))
            if result is not None and any(
                    not _equal(result.get(key), _span_value(spans, key))
                    for key in written):
                raise ValueError("the moved variables would not keep their "
                                 "values in %s" % target)
            self._write(target, text)
        return written

    def _append_ini_options(self, target, site_text, changed, label):
        """Append changed options from site_text, with comments, to target.

        Where Kayobe merges the files, as for kolla-build.conf, an option
        that target already sets took precedence, so it is dropped. Where it
        concatenates them, as for kolla/config, both reached the service,
        and cannot be told apart once in the same file.
        """
        merged = target.endswith("/kolla/kolla-build.conf")
        existing_text = self._existing(target)
        existing = _parse_ini(existing_text) if existing_text else None
        texts = ini_option_text(site_text)
        blocks, written = [], []
        for section, options in changed.items():
            block = []
            for key, value in options.items():
                if existing and existing.has_option(section, key):
                    if not merged:
                        raise ValueError(
                            "[%s] %s is set in %s too, and Kayobe "
                            "concatenates the files" % (section, key, target))
                    self._dropped(label, "[%s] %s" % (section, key), target)
                    continue
                comments, option = texts.get(
                    (section, key), ("", "%s = %s\n" % (key, value)))
                block.append(keep_comments(comments, self.base_comments) +
                             option.rstrip("\n"))
                written.append("[%s] %s" % (section, key))
            if block:
                blocks.append("[%s]\n%s\n" % (section, "\n".join(block)))
        if blocks:
            text = existing_text or ""
            if text and not text.endswith("\n"):
                text += "\n"
            # A repeated section header is valid for Kayobe's INI merging.
            text += ("\n" if text else "") + "%s%s\n%s" % (
                MOVED_FROM, label, "\n".join(blocks))
            self._write(target, text)
        return written

    def _append_inventory(self, target, site_text, changed, label):
        """Append changed inventory entries, with comments, to target.

        Entries that target already has took precedence or were already
        merged: they are dropped.
        """
        existing_text = self._existing(target)
        existing = parse_inventory(existing_text or "")
        site = parse_inventory(site_text)
        headings = self._site_headings(site_text, existing_text, ini=True)
        blocks, written, extend = [], [], {}
        for section, keys in changed.items():
            have = existing.get(section)
            lines = []
            for key in keys:
                comments, line = site[section]["entries"][key]
                if have and key in have["entries"]:
                    if not _host_section(section):
                        self._dropped(label, "[%s] %s" % (section, key),
                                      target)
                        continue
                    # Ansible merges the inline variables of a host from
                    # each inventory: add those the environment lacks.
                    present = _inline_variables(have["entries"][key][1])
                    missing = [text for name, text
                               in _inline_variables(line).items()
                               if name not in present]
                    if not missing:
                        self._dropped(label, "[%s] %s" % (section, key),
                                      target)
                        continue
                    # Add them to the environment's line for the host, as a
                    # host may be listed only once in a group.
                    extend[(section, key)] = missing
                    written.append("[%s] %s" % (section, key))
                    continue
                lines.append(keep_comments(comments, self.base_comments) +
                             line)
                written.append("[%s] %s" % (section, key))
            if not lines and (have or keys):
                continue
            header = "" if have else headings.get(section, "") + \
                keep_comments(site[section]["comments"], self.base_comments)
            blocks.append("%s[%s]\n%s" % (
                header, section, "".join(line + "\n" for line in lines)))
            if not keys:
                written.append("[%s]" % section)
        if extend:
            existing_text = _extend_host_lines(existing_text, dict(extend))
        if blocks or extend:
            text = existing_text or ""
            if text and not text.endswith("\n"):
                text += "\n"
            if blocks:
                # Ansible merges a repeated section header into the same
                # group.
                text += ("\n" if text else "") + "%s%s\n%s" % (
                    MOVED_FROM, label, "\n".join(blocks))
            self._write(target, text)
        return written

    def _is_yaml_variables(self, rel):
        # Kayobe loads .json variables files too, and JSON is YAML.
        return (("/" not in rel and rel.endswith(YAML_SUFFIXES)) or
                rel == "kolla/globals.yml" or
                rel.startswith(("inventory/group_vars/",
                                "inventory/host_vars/")))

    def _is_merged_ini(self, rel):
        """Whether an environment can add options to this INI file."""
        if rel == "kolla/kolla-build.conf":
            return True
        return rel.startswith("kolla/config/") and \
            is_merged_kolla_config(rel[len("kolla/config/"):])

    def _find_kolla_config_settings(self):
        """Find settings that change how kolla/config files are combined.

        Settings that keep the default behaviour are allowed, and so are
        extra rules, which are checked for each file.

        :returns: a description of a file that sets a variable that may
            change how kolla/config is combined, or that cannot be read, or
            None; and a list of extra rules.
        """
        extra_rules = []
        for path, source in self._vars_files(self.pathspec):
            # Any variables file, in the base configuration or an
            # environment, including extensionless group_vars files.
            env = re.match(r"environments/([^/]+)/", path[len(self.prefix):])
            if env and env.group(1) in self.unused_envs:
                continue
            rel = re.sub(r"^environments/[^/]+/", "", path[len(self.prefix):])
            if re.fullmatch(r"inventory/[^/]+", rel):
                # Group variables in an inventory, such as [all:vars].
                try:
                    text = self._source_text(source)
                    kind = inventory_format(path, text)
                    if kind == "ignored":
                        continue
                    if kind != "ini":
                        if "kolla_openstack_custom_config_" in text:
                            return ("%s may set kolla_openstack_custom_"
                                    "config_* variables" % path), []
                        continue
                    names = []
                    for section, info in parse_inventory(text).items():
                        if section.endswith(":vars"):
                            names += info["entries"]
                        elif _host_section(section):
                            names += [
                                name for entry in info["entries"].values()
                                for name in _inline_variables(entry[1])]
                except (ValueError, UnicodeDecodeError) as e:
                    return ("%s cannot be read (%s), and may set "
                            "kolla_openstack_custom_config_* variables" %
                            (path, e)), []
                for name in names:
                    if KOLLA_CONFIG_SETTINGS.match("%s:" % name):
                        return "%s sets %s" % (path, name), []
                continue
            if not self._is_yaml_variables(rel):
                continue
            try:
                text = self._source_text(source)
            except (ValueError, UnicodeDecodeError) as e:
                return ("%s cannot be read (%s), and may set "
                        "kolla_openstack_custom_config_* variables" %
                        (path, e)), []
            variables = self._variables(text)
            for name in variables:
                if not KOLLA_CONFIG_SETTINGS.match("%s:" % name):
                    continue
                value = variables[name]
                if name in KOLLA_CONFIG_DEFAULTS and \
                        value in KOLLA_CONFIG_DEFAULTS[name]:
                    continue
                if name == "kolla_openstack_custom_config_rules_extra" and \
                        isinstance(value, list) and all(
                            isinstance(rule, dict) and
                            isinstance(rule.get("glob"), str) and
                            isinstance(rule.get("priority"), int)
                            for rule in value):
                    extra_rules += [(rule, path) for rule in value]
                    continue
                return "%s sets %s" % (path, name), []
        return None, extra_rules

    def _extra_rule(self, rel):
        """An extra custom config rule that decides how a file is combined.

        :returns: a description of the rule, or None.
        """
        rule, where = matching_kolla_config_rule(
            [(rule, None) for rule in default_kolla_config_rules()] +
            self.kolla_config_rules, rel[len("kolla/config/"):])
        if where is None:
            return None
        return "the rule for %s in %s" % (rule["glob"], where)

    @staticmethod
    def _is_kolla_config(rel):
        return rel.startswith("kolla/config/") or \
            rel == "kolla/kolla-build.conf"

    def _move_file(self, path, target, keep=False):
        """Move a file, keeping a symlink a symlink to the same file.

        With keep, copy it instead, leaving the original in place.

        A regular file is copied from the working tree, which matches HEAD,
        as git filters such as Git LFS store something else in the blob.
        """
        self._check_target_path(target)
        if path in self.relinked and not keep:
            # Recreated once the file it links to is moved, or not.
            self.deferred_links.append((path, target))
            return
        mode = self._mode("HEAD", path)
        if mode == SYMLINK_MODE:
            link = self._show_text("HEAD", path)
            if not os.path.isabs(link):
                linked = os.path.normpath(
                    os.path.join(os.path.dirname(path), link))
                link = os.path.relpath(linked, os.path.dirname(target))
            self._remember(target)
            os.makedirs(os.path.dirname(self._path(target)), exist_ok=True)
            os.symlink(link, self._path(target))
        else:
            with open(self._path(path), "rb") as f:
                self._write(target, f.read())
            # Keep its permissions, such as those of a private key.
            shutil.copymode(self._path(path), self._path(target))
        if keep:
            self.report.moved.append("%s copied to %s" % (path, target))
            return
        self.remove.append(path)
        self.moved_to[path] = target
        self.report.moved.append("%s -> %s" % (path, target))

    def _relinked(self, diff):
        """Symlinks the site added that can be recreated in the target.

        They link to a regular file in the configuration, outside hooks/
        and ansible/, which stay in the base configuration.
        """
        relinked = set()
        for file_status, path in diff:
            rel = path[len(self.prefix):]
            if file_status != "A" or not path.startswith(self.prefix) or \
                    self._mode("HEAD", path) != SYMLINK_MODE or \
                    rel.startswith(("hooks/", "ansible/", "environments/")):
                continue
            link = self._show_text("HEAD", path)
            if os.path.isabs(link):
                continue
            linked = os.path.normpath(os.path.join(os.path.dirname(path),
                                                   link))
            if linked.startswith("..") or os.path.isabs(linked):
                # Outside the repository.
                continue
            if linked.startswith(self.prefix) and not linked.startswith(
                    (self.prefix + "hooks/", self.prefix + "ansible/",
                     self.envs + "/")) and \
                    self._mode("HEAD", linked) in ("100644", "100755"):
                relinked.add(path)
        return relinked

    def _recreate_links(self):
        """Recreate the deferred symlinks in the target environment.

        Each links to where the file it linked to is now: the target
        environment's copy if it moved, or else the base file.
        """
        for path, target in self.deferred_links:
            link = self._show_text("HEAD", path)
            linked = os.path.normpath(os.path.join(os.path.dirname(path),
                                                   link))
            if self._exists(target):
                self.report.manual.append(
                    "%s: %s exists too: file left as it is" % (path, target))
                continue
            if linked in self.restore and \
                    os.path.dirname(path) + ".conf" != linked:
                # The base file now has the baseline's content, and the
                # site's changes to it are in the environment's file. Only
                # a service's file linking to the service's file above it,
                # such as nova/nova-api.conf to nova.conf, still gets them,
                # as Kolla merges that file in too, and only additions move.
                self.report.manual.append(
                    "%s: links to %s, whose changes moved into %s: file "
                    "left as it is" % (path, linked, self.target_root))
                continue
            if linked in self.remove and linked not in self.moved_to:
                self.report.manual.append(
                    "%s: links to %s, which is removed: file left as it is"
                    % (path, linked))
                continue
            final = self.moved_to.get(linked, linked)
            self._remember(target)
            os.makedirs(os.path.dirname(self._path(target)), exist_ok=True)
            os.symlink(os.path.relpath(final, os.path.dirname(target)),
                       self._path(target))
            self.remove.append(path)
            self.report.moved.append("%s -> %s: links to %s" % (
                path, target, final))

    def _find_links(self):
        """Map files in the configuration to the symlinks to them.

        Files under ansible/ are left out, as they stay in the base
        configuration.
        """
        links = {}
        config = os.path.normpath(self._path(self.prefix))
        # Symlinks anywhere in the repository may point into the
        # configuration.
        for mode, path in self._ls_tree():
            if mode != SYMLINK_MODE:
                continue
            linked = os.path.normpath(
                os.path.join(self.root, self._link_target(path)))
            rel = os.path.relpath(linked, config)
            if not rel.startswith(("..", "ansible/")):
                links.setdefault(self.prefix + rel, []).append(path)
        return links

    def _links_into_configuration(self, path):
        """Whether a symlink points at a file this migration may move."""
        return any(path in paths for paths in self.links.values())

    def _migrate_file(self, status, path):
        rel = path[len(self.prefix):]
        target = "%s/%s" % (self.target_root, rel)
        flag = self.report.manual.append
        # Commented-out variables the site added move with the variable
        # below them, but not the base file's placeholders.
        base_data = self._show(self.base, path) or b""
        self.base_comments = comment_lines(base_data.decode(errors="replace"))

        if status != "D" and self._mode("HEAD", path) not in (
                "100644", "100755", SYMLINK_MODE):
            flag("%s: not a file or a symlink, such as a git submodule: "
                 "left as it is" % path)
            return
        if path not in self.relinked and \
                self._links_into_configuration(path):
            flag("%s: symlink to a file in the configuration, which may be "
                 "moved too: file left as it is" % path)
            return
        # A link the site added is recreated in the environment, unless
        # this file's variables would be added to the environment's own
        # copy, and it removed, leaving the link without a target.
        appended = status == "A" and self._exists(
            "%s/%s" % (self.target_root, rel))
        linked_by = [link for linked, links in self.links.items()
                     if path == linked or path.startswith(linked + "/")
                     for link in links
                     if link not in self.relinked or appended]
        if linked_by:
            flag("%s: %s links to it: file left as it is" %
                 (path, ", ".join(linked_by)))
            return
        if os.path.basename(rel).startswith(".") or (
                "/" not in rel and not rel.endswith(YAML_SUFFIXES)):
            self.report.kept.append(
                "%s: not Kayobe configuration that an environment can "
                "hold" % path)
            return
        if rel.startswith(("hooks/", "ansible/")):
            if status == "A":
                self.report.kept.append(
                    "%s: hooks and custom playbooks stay in the base "
                    "configuration. As a file the site added, it does not "
                    "conflict with the baseline" % path)
            else:
                flag("%s: file in the baseline %s by the site: file left "
                     "as it is" % (path, "deleted" if status == "D"
                                   else "changed"))
            return
        if status == "D":
            flag("%s: deleted by the site. An environment cannot delete a "
                 "file: check it is still unwanted" % path)
            return
        mode = self._mode("HEAD", path)
        if status != "A" and mode == SYMLINK_MODE:
            flag("%s: symlink in the baseline changed by the site: file left "
                 "as it is" % path)
            return
        if rel.startswith("environments/"):
            flag("%s: change to an environment that is in the baseline" %
                 path)
            return

        if rel in ACTIVE_ENVIRONMENT_FILES or \
                rel.startswith(ACTIVE_ENVIRONMENT_PREFIXES):
            if self.had_site_envs:
                flag("%s: Kayobe reads this only from the active "
                     "environment, so while environments are in use the "
                     "base copy is unused. Check each environment has its "
                     "own, then remove it" % path)
            elif status != "A" or self._exists(target):
                flag("%s: Kayobe reads this only from the active "
                     "environment: move it by hand" % path)
            else:
                # Copy it, so that a command run with no environment, which
                # would otherwise generate a new one, such as new passwords,
                # still finds it.
                self._move_file(path, target, keep=True)
                self.report.notes.append(
                    "%s: Kayobe reads this only from the active environment, "
                    "so it was copied into %s. Remove the base copy once "
                    "every command uses the environment" %
                    (path, self.target_root))
            return

        if rel.startswith("inventory/") and status == "A" and \
                not self._exists(target):
            # The base inventory has no such file, so move it whole, with
            # the site's other inventory files. It is read after the base
            # inventory, which may change the order of a group's hosts, or
            # which group's variables win, where both set them.
            if rel.startswith(("inventory/group_vars/",
                               "inventory/host_vars/")):
                self._check_base_vars_layout(rel)
                self._check_vars_layout(rel)
            self._move_file(path, target)
            return
        try:
            if self._is_yaml_variables(rel):
                self._migrate_variables(status, path, rel, target)
                return
            if rel.startswith("kolla/config/") and \
                    self.kolla_config_settings:
                flag("%s: %s, which changes how Kayobe combines kolla/config "
                     "files: file left as it is" %
                     (path, self.kolla_config_settings))
                return
            if rel.startswith("inventory/") and "/" not in rel[10:]:
                if mode != "100644" or \
                        os.path.splitext(rel)[1] not in ("", ".ini"):
                    flag("%s: inventory script, link or plugin "
                         "configuration %s by the site: file left as it is" %
                         (path, "added" if status == "A" else "changed"))
                    return
                self._migrate_entries(
                    status, path, target, inventory_changes,
                    self._append_inventory,
                    "An environment can only add to the inventory, after "
                    "the base configuration's hosts and those it has",
                    self._inventory_conflicts)
                return
            if rel.startswith("inventory/") and not re.match(
                    r"inventory/(group|host)_vars/", rel):
                flag("%s: inventory source in a subdirectory, which may "
                     "change the order of hosts: file left as it is" % path)
                return
            if self._is_kolla_config(rel):
                if status == "A" and not self._exists(target):
                    self._move_file(path, target)
                    return
                if self._is_merged_ini(rel):
                    rule = rel.startswith("kolla/config/") and \
                        self._extra_rule(rel)
                    if rule:
                        flag("%s: %s may change how Kayobe combines it: file "
                             "left as it is" % (path, rule))
                        return
                    self._migrate_entries(
                        status, path, target, ini_changes,
                        self._append_ini_options,
                        "Kayobe concatenates INI files, so an environment can "
                        "only add options")
                    return
        except (ValueError, UnicodeDecodeError, yaml.YAMLError,
                configparser.Error) as e:
            flag("%s: cannot be moved automatically (%s): file left as it is"
                 % (path, e))
            return

        if status == "A":
            # Not in the baseline, so it cannot conflict with it.
            self.report.kept.append(
                "%s: added by the site, and not in the baseline, so it does "
                "not conflict with it" % path)
            return
        if self._exists(target):
            flag("%s: %s exists too. Kayobe uses both: merge them by hand" %
                 (path, target))
            return
        flag("%s: changed by the site, and cannot be moved automatically" %
             path)

    def _check_vars_layout(self, rel):
        """Check that Ansible will read the target group or host vars.

        For each group or host, Ansible reads only the first of <name>,
        which may be a directory, <name>.yml, <name>.yaml and <name>.json
        that exists in an inventory.
        """
        parts = rel.split("/")
        if parts[0] != "inventory" or len(parts) < 3:
            return
        entity = vars_entity(parts[2]) if len(parts) == 3 else parts[2]
        top = self._path("%s/inventory/%s" % (self.target_root, parts[1]))
        for name in [entity] + [entity + ext
                                for ext in (".yml", ".yaml", ".json")]:
            found = os.path.join(top, name)
            if os.path.lexists(found):
                if name != parts[2] or \
                        os.path.isdir(found) != (len(parts) > 3):
                    raise ValueError(
                        "the environment has %s, so Ansible would not read "
                        "%s/%s" % (found[len(self._path("")):],
                                   self.target_root, rel))
                return

    def _check_base_vars_layout(self, rel):
        """Check that one file or directory holds a group or host's vars.

        Ansible reads only the first that exists, so moving one could make
        another take effect, or stop it taking effect.
        """
        parts = rel.split("/")
        if parts[0] != "inventory" or len(parts) < 3:
            return
        entity = vars_entity(parts[2]) if len(parts) == 3 else parts[2]
        top = "%sinventory/%s/" % (self.prefix, parts[1])
        names = [entity + ext for ext in ("", ".yml", ".yaml", ".json")]
        found = [path[len(top):] for path in self._ls(
            *[top + name for name in names], recursive=False)]
        if len(found) > 1:
            raise ValueError("the base configuration has %s, and Ansible "
                             "reads only the first" %
                             " and ".join(top + name for name in found))

    def _migrate_variables(self, status, path, rel, target):
        """Move the variables the site added or changed in a YAML file."""
        flag = self.report.manual.append
        self._check_base_vars_layout(rel)
        self._check_vars_layout(rel)
        site_text = self._head_text(path)
        base_text = self._show_text(self.base, path)
        deep_merged = rel == "kolla/globals.yml"
        if status == "A" and not self._exists(target):
            # Move a file the site added as it is, if that keeps precedence.
            keys = list(self._variables(site_text))
            if not self._overridden(rel, keys) and \
                    not self._environment_sets(target, keys):
                self._move_file(path, target)
                return
        if any(text and text.startswith("$ANSIBLE_VAULT") for text in
               (self._head_text(path, decrypt=False), base_text)):
            # Moving variables on their own would write them decrypted.
            raise ValueError("encrypted with Ansible Vault, so its variables "
                             "cannot be moved on their own")
        changed, removed = yaml_changes(base_text, site_text, deep_merged)
        if removed:
            flag("%s: the site removed %s. An environment cannot unset a "
                 "variable: file left as it is" % (path, ", ".join(removed)))
            return
        overridden = self._overridden(rel, changed)
        if overridden:
            flag("%s: %s. Once in an environment, the site's value would "
                 "override these, which it does not now: file left as it is"
                 % (path, ", ".join(overridden)))
            return
        written = changed and self._append_yaml_variables(
            target, site_text, changed, path, deep_merged)
        self._finish(status, path, base_text, site_text, target,
                     bool(changed), written)

    def _migrate_entries(self, status, path, target, changes, append,
                         why, conflicts=None):
        """Move the INI options or inventory entries the site changed."""
        site_text = self._show_text("HEAD", path)
        base_text = self._show_text(self.base, path) or ""
        changed, problems = changes(base_text, site_text)
        if conflicts and not problems:
            problems = conflicts(path, base_text, changed)
        if problems:
            self.report.manual.append(
                "%s: the site %s. %s: file left as it is" %
                (path, "; ".join(problems), why))
            return
        if changed and status == "A" and not self._exists(target):
            self._move_file(path, target)
            return
        written = changed and append(target, site_text, changed, path)
        self._finish(status, path, base_text, site_text, target,
                     bool(changed), written)

    def _finish(self, status, path, base_text, site_text, target, changed,
                written):
        """Restore or remove a file once its changes are moved.

        :param changed: whether the file has changes other than to comments
            and formatting.
        :param written: what was moved.
        """
        lost = self._lost_comments(base_text, site_text, target)
        self._done(status, path)
        if not changed:
            self.report.notes.append(
                "%s: only comments or formatting differ from the baseline: "
                "restored%s" % (path, ", dropping: %s" % " / ".join(lost)
                                if lost else ""))
            return
        if written:
            self.report.moved.append("%s -> %s: %s" % (
                path, target, ", ".join(written)))
        if lost:
            # Comments do not change the configuration: the base file keeps
            # the baseline's.
            self.report.notes.append(
                "%s: comments the site added that are not above a moved "
                "variable, option or entry were dropped: %s" %
                (path, " / ".join(lost)))

    def _inventory_conflicts(self, path, base_text, changed):
        """Changes to an inventory file that other inventory files affect.

        Ansible reads the base configuration's inventory files in sorted
        order, then each environment's. Moved entries come after all base
        files and after the target environment's own entries, so they cannot
        be moved if another file sets the same group variable, or the same
        variable for a moved host. A moved host may come after hosts that
        other files list in the same group, which is accepted.
        """
        site = parse_inventory(self._show_text("HEAD", path))
        # Variables in the target environment's file of the same name are
        # handled when appending to it, but not the order of its hosts.
        same = self.target_root + "/" + path[len(self.prefix):]
        others = []
        for mode, other in self._ls_tree(self.prefix + "inventory/",
                                         self.target_root + "/inventory/",
                                         recursive=False):
            if other == path:
                continue
            if mode == "100755":
                return ["has entries that the inventory script %s may "
                        "affect" % other]
            if mode == "040000" and os.path.basename(other) not in (
                    "group_vars", "host_vars"):
                return ["has entries that inventory sources in %s may "
                        "affect" % other]
            if mode in ("100644", SYMLINK_MODE):
                others.append(other)
        problems = []
        for section, keys in changed.items():
            if not _host_section(section):
                continue
            for key in keys:
                elsewhere = {s: i for s, i in site.items() if s != section}
                if _clashing_variables(site[section]["entries"][key][1],
                                       elsewhere, key):
                    problems.append(
                        "changed [%s] %s, which another group in the file "
                        "sets the same variables for" % (section, key))
        for other in others:
            try:
                text = self._head_text(other)
                kind = inventory_format(other, text)
                if kind == "ignored":
                    continue
                if kind != "ini":
                    raise ValueError("a %s inventory" % kind.upper())
                sections = parse_inventory(text)
            except (ValueError, UnicodeDecodeError) as e:
                return ["has entries that %s may affect, which cannot be "
                        "read (%s)" % (other, e)]
            for section, keys in changed.items():
                entries = sections.get(section, {"entries": {}})["entries"]
                if other == same and not _host_section(section):
                    clash = []
                elif section.endswith(":vars"):
                    clash = [k for k in keys if k in entries]
                elif _host_section(section):
                    # Hosts other files list in the group may now come
                    # first, which is accepted. But a host's inline
                    # variables are host variables, set by whichever
                    # inventory source Ansible reads last. In the file of
                    # the same name, the host's line in this section is
                    # extended, but its other lines come before it.
                    setting = sections if other != same else {
                        s: i for s, i in sections.items() if s != section}
                    clash = [k for k in keys if _clashing_variables(
                        site[section]["entries"][k][1], setting, k)]
                else:
                    clash = []
                problems += ["changed [%s] %s, which %s affects" %
                             (section, key, other) for key in clash]
        return problems

    def _lost_comments(self, base_text, site_text, target):
        """Comments the site added that were not moved."""
        def comments(text):
            return [line.strip() for line in (text or "").splitlines()
                    if line.strip().startswith(("#", ";"))]
        base = set(comments(base_text))
        moved = set(comments(self._read(target)
                             if os.path.isfile(self._path(target)) else ""))
        return [line for line in comments(site_text)
                if line not in base and line not in moved]

    def _done(self, status, path):
        """Restore a changed base file, or remove one the site added."""
        if status == "A":
            self.remove.append(path)
        else:
            self.restore.append(path)

    def _environment_file(self, env):
        """Path and contents of an environment's .kayobe-environment."""
        path = "%s/%s/.kayobe-environment" % (self.envs, env)
        if not self._exists(path):
            return path, {}
        try:
            data = _load_yaml(self._read(path)) or {}
        except (ValueError, yaml.YAMLError) as e:
            raise exception.Error("%s is invalid: %s" % (self._path(path), e))
        if not isinstance(data.get("dependencies") or [], list):
            raise exception.Error("%s is invalid: dependencies is not a "
                                  "list" % self._path(path))
        return path, data

    def _dependencies(self, env):
        return self._environment_file(env)[1].get("dependencies") or []

    def _created_by_migration(self, env):
        """Whether an earlier run created an environment."""
        if env == DEFAULT_SHARED_ENVIRONMENT:
            return True
        data = self._show("HEAD", "%s/%s/.kayobe-environment" %
                          (self.envs, env)) or b""
        if CREATED_BY.encode() in data:
            return True
        # Or with the marker removed: look for moved variables.
        for path in self._ls("%s/%s/" % (self.envs, env)):
            data = self._show("HEAD", path) or b""
            if MOVED_FROM.encode() in data:
                return True
        return False

    def _find_shared(self, site_envs):
        """Find the environment to move configuration into.

        This is the site environment that all other site environments
        already use as their lowest precedence dependency, for example one
        created by an earlier run. If there is no such environment and no site
        environment depends on another, a new one is named from the common
        prefix of the site environments. Otherwise the choice is ambiguous.
        """
        if len(site_envs) == 1 and not self._dependencies(site_envs[0]) and \
                self._created_by_migration(site_envs[0]):
            # The only site environment, created by an earlier run when
            # there were none. Its values already override the base
            # configuration, so moving more into it keeps precedence.
            LOG.info("Using %s, the only site environment, created by an "
                     "earlier run", site_envs[0])
            return site_envs[0]
        config_path = self._path(self.prefix)
        orders = {env: utils.EnvironmentFinder(config_path, env).ordered()
                  for env in site_envs}
        candidates = []
        for env in site_envs:
            others = [other for other in site_envs if other != env]
            if others and not self._dependencies(env) and \
                    all(orders[other][0] == env for other in others):
                candidates.append(env)
        if len(candidates) == 1:
            LOG.info("Using %s, the lowest precedence dependency of the "
                     "site environments", candidates[0])
            return candidates[0]
        for env in site_envs:
            # An environment added since the shared one was set up, which
            # does not depend on it yet.
            users = [other for other in site_envs
                     if other != env and env in orders[other]]
            new = [other for other in site_envs if other != env and
                   other not in users and not self._dependencies(other)]
            if users and new and not self._dependencies(env) and \
                    all(orders[other][0] == env for other in users) and \
                    len(users) + len(new) == len(site_envs) - 1:
                raise exception.Error(
                    "%s do not depend on %s, the lowest precedence "
                    "dependency of the other site environments. Add it as "
                    "their first dependency if they should have its "
                    "configuration, then run again. Otherwise, specify a "
                    "new environment with --shared-environment" %
                    (", ".join(new), env))
        shared = [env for env in site_envs
                  if any(env in orders[other][:-1] for other in site_envs)]
        if candidates or shared:
            raise exception.Error(
                "Cannot tell which environment to move configuration into: "
                "site environments %s are dependencies of others. Specify "
                "one with --shared-environment, or a new name to create an "
                "environment below all the others" %
                ", ".join(candidates or shared))
        return shared_environment_name(site_envs)

    def _check_merge_target(self, target_env, site_envs):
        """Check that merging into an existing environment is safe.

        Configuration moved out of the base configuration must keep the
        lowest precedence, and other site environments must not gain the
        target's own configuration. That holds if the target has no
        dependencies, and every other site environment already has it first
        in its resolved order.
        """
        advice = ("Name a new environment with --shared-environment, to "
                  "create one below the others instead")
        if self._dependencies(target_env):
            raise exception.Error(
                "Cannot move configuration into %s: it has dependencies, "
                "which would take precedence over the moved configuration. "
                "%s" % (target_env, advice))
        config_path = self._path(self.prefix)
        for env in site_envs:
            ordered = utils.EnvironmentFinder(config_path, env).ordered()
            if target_env not in ordered:
                raise exception.Error(
                    "Cannot move configuration into %s: %s does not depend "
                    "on it, and would gain its configuration. Add it as the "
                    "first dependency of %s if it should have it. %s" % (
                        target_env, env, env, advice))
            if ordered[0] != target_env:
                raise exception.Error(
                    "Cannot move configuration into %s: in %s, %s takes "
                    "precedence over %s. %s" % (
                        target_env, env, target_env, ordered[0], advice))

    def _add_dependency(self, env, shared):
        """Make shared the first, so lowest precedence, dependency of env."""
        path, data = self._environment_file(env)
        dependencies = data.get("dependencies") or []
        ordered = utils.EnvironmentFinder(self._path(self.prefix),
                                          env).ordered()
        if ordered[0] == shared:
            return
        text = self._read(path) if self._exists(path) else ""
        if shared in dependencies:
            # Listed, but not first: move it to the front.
            dependencies = [d for d in dependencies if d != shared]
            text = ""
        # Insert into a block list, to keep the file's comments and layout.
        match = re.search(r"^dependencies:[ \t]*\n(?=([ \t]*)- )", text,
                          re.MULTILINE)
        if match:
            text = "%s%s- %s\n%s" % (text[:match.end()], match.group(1),
                                     shared, text[match.end():])
        else:
            data["dependencies"] = [shared] + dependencies
            text = "---\n" + yaml.safe_dump(data, default_flow_style=False)
        self._write(path, text)
        self.report.moved.append("%s: added dependency on %s" %
                                 (path, shared))

    def run(self):
        status = self._git("status", "--porcelain", "--untracked-files=no",
                           "--", self.pathspec)
        if status.strip():
            raise exception.Error("Kayobe configuration has uncommitted "
                                  "changes")
        self.base = self._git("merge-base", "HEAD", self.baseline).strip()

        baseline_envs = self._env_dirs(self.base)
        clashing = sorted((self._env_dirs("HEAD") - baseline_envs) &
                          self._env_dirs(self.baseline))
        if clashing:
            raise exception.Error(
                "The baseline has added environments with the same names as "
                "site environments: %s. Rename the site environments, or "
                "merge the baseline first" % ", ".join(clashing))
        on_disk = self._path(self.envs)
        if os.path.isdir(on_disk):
            uncommitted = sorted(
                name for name in os.listdir(on_disk)
                if os.path.isdir(os.path.join(on_disk, name)) and
                name not in self._env_dirs("HEAD"))
            if uncommitted:
                raise exception.Error(
                    "Environments %s are not committed, so cannot be given "
                    "the moved configuration: commit or remove them" %
                    ", ".join(uncommitted))
        site_envs = sorted(self._env_dirs("HEAD") - baseline_envs)
        left_out = []
        if self.site_environments is not None:
            given = set(self.site_environments)
            # The target environment may be new.
            unknown = sorted(given - set(site_envs) - {self.environment})
            if unknown:
                raise exception.Error(
                    "%s: not committed site environments, which are not in "
                    "the baseline" % ", ".join(unknown))
            if self.implicit_target and self.environment not in site_envs \
                    and site_envs:
                # Likely a typo, which would leave the others without the
                # moved configuration.
                raise exception.Error(
                    "%s is not a committed site environment. The site "
                    "environments are %s. To use a new environment, add "
                    "%s/%s/.kayobe-environment containing 'dependencies: "
                    "[]', and commit it first" % (
                        self.environment, ", ".join(site_envs),
                        self._path(self.envs), self.environment))
            # Keep the site environments they depend on, such as the shared
            # environment, if it exists.
            pending = list(given)
            while pending:
                for env in self._dependencies(pending.pop()):
                    if env in site_envs and env not in given:
                        given.add(env)
                        pending.append(env)
            left_out = [env for env in site_envs
                        if env not in given and env != self.environment]
            site_envs = [env for env in site_envs if env not in left_out]
        self.left_out = left_out
        linked = [env for env in site_envs
                  if self._env_entries("HEAD")[env] == SYMLINK_MODE]
        if linked:
            raise exception.Error(
                "Site environments %s are symlinks. Kayobe follows them, "
                "but a dependency cannot be added through one: make them "
                "directories, or add the dependency by hand" %
                ", ".join(linked))
        if self.environment is not None and (
                self.environment in ("", "kayobe") or
                self.environment.startswith(".") or
                "/" in self.environment or os.sep in self.environment or
                yaml.safe_load(self.environment) != self.environment):
            raise exception.Error("Invalid environment name %r" %
                                  self.environment)
        target_env = self.environment or self._find_shared(site_envs)
        self.target_root = "%s/%s" % (self.envs, target_env)
        if target_env in baseline_envs or (
                target_env not in site_envs and
                target_env in self._env_dirs(self.baseline)):
            raise exception.Error("Kayobe environment %s is in the "
                                  "baseline" % target_env)
        # Whether any site environment, the target included, is in use, and
        # so reads files that only the active environment can hold.
        self.had_site_envs = bool(site_envs)
        if target_env in site_envs:
            site_envs.remove(target_env)
            self._check_merge_target(target_env, site_envs)
            # Ignored files too, as files written are staged even if
            # ignored.
            if self._git("status", "--porcelain", "--ignored", "--",
                         self.target_root):
                raise exception.Error("%s has untracked or ignored files" %
                                      self._path(self.target_root))
        elif os.path.lexists(self._path(self.target_root)):
            raise exception.Error("%s exists but is not in git" %
                                  self._path(self.target_root))

        for env in site_envs:
            path = "%s/%s/.kayobe-environment" % (self.envs, env)
            if os.path.islink(self._path(path)):
                raise exception.Error("%s is a symlink: make it a file, so "
                                      "that a dependency can be added to "
                                      "it" % self._path(path))
        self.report = MigrationReport(target_env)
        if left_out:
            self.report.notes.append(
                "%s: site environments not given, which do not get the "
                "moved configuration" % ", ".join(left_out))
        self.restore, self.remove = [], []
        # What may be written: see _check_writable.
        self.baseline_envs = baseline_envs | self._env_dirs(self.baseline)
        self.dependency_files = {"%s/%s/.kayobe-environment" % (self.envs, env)
                                 for env in site_envs}
        # Baseline environments that no site environment uses, such as CI
        # environments, which may have secrets the site cannot decrypt.
        used = set()
        for env in site_envs + [target_env]:
            used.update(utils.EnvironmentFinder(self._path(self.prefix),
                                                env).ordered())
        self.unused_envs = baseline_envs - used
        self.kolla_config_settings, self.kolla_config_rules = \
            self._find_kolla_config_settings()
        self.links = self._find_links()
        self.group_hosts = self._find_group_hosts(
            sorted(set(site_envs) | {target_env}))
        try:
            self._migrate(site_envs)
            self._add_details()
            if self.dry_run:
                self.report.dry_run = True
                # Everything written is in the index, as git add -f added it.
                self.report.diff = self._git(
                    "diff", "--no-color", "--no-textconv", "--find-renames",
                    "--cached", "HEAD", "--", self.pathspec)
        except BaseException:
            self._roll_back()
            raise
        if self.dry_run:
            self._roll_back(failed=False)
        return self.report

    def _add_details(self):
        """Show the site's changes that each manual item is about."""
        for i, message in enumerate(self.report.manual):
            path = message.split(": ", 1)[0]
            if not path.startswith(self.prefix) or path == self.prefix:
                continue
            # --no-textconv: a diff driver may decrypt Ansible Vault files,
            # which must not be written to the report.
            diff = self._git("diff", "--no-color", "--no-textconv", "-U2",
                             self.base, "HEAD", "--", ":(literal)" + path)
            hunks = _diff_hunks(diff)
            words = set(re.findall(r"[\w-]+(?:\.[\w-]+)*",
                                   message[len(path):]))
            relevant = [h for h in hunks if _hunk_keys(h) & words]
            lines = [line for h in (relevant or hunks) for line in h]
            if len(lines) > DETAIL_LINES:
                lines = lines[:DETAIL_LINES] + [
                    "... %d more lines" % (len(lines) - DETAIL_LINES)]
            if lines:
                self.report.details[i] = lines

    def _migrate(self, site_envs):
        target_env = self.report.target_environment
        excludes = [":(exclude)%s/%s" % (self.envs, e)
                    for e in site_envs + self.left_out + [target_env]]
        # -z: paths are not quoted, whatever characters they contain.
        diff = self._git("diff", "-z", "--name-status", "--no-renames",
                         self.base, "HEAD", "--", self.pathspec,
                         *excludes).split("\0")
        entries = list(zip(diff[0::2], diff[1::2]))
        self.relinked = self._relinked(entries)
        self.deferred_links, self.moved_to = [], {}
        for file_status, path in entries:
            try:
                self._migrate_file(file_status, path)
            except ValueError as e:
                # Raised before anything for the file is written.
                self.report.manual.append(
                    "%s: cannot be moved automatically (%s): file left as "
                    "it is" % (path, e))
        self._recreate_links()

        changed = [path for path in self.restore + self.remove
                   if path.startswith(self.envs + "/")]
        if changed:
            raise exception.Error("Refusing to restore or remove %s, in an "
                                  "environment" % ", ".join(changed))
        # Paths from the diff are file names, not patterns.
        if self.restore:
            self._git("--literal-pathspecs", "checkout", self.base, "--",
                      *self.restore)
        if self.remove:
            self._git("--literal-pathspecs", "rm", "-q", "--cached", "--",
                      *self.remove)
            for path in self.remove:
                os.remove(self._path(path))

        # Kayobe cannot load an environment inventory directory with no
        # inventory source in it, such as one holding only group_vars.
        inventory = "%s/inventory" % self.target_root
        if os.path.isdir(self._path(inventory)) and not any(
                os.path.isfile(os.path.join(self._path(inventory), name))
                for name in os.listdir(self._path(inventory))):
            self._write(inventory + "/hosts",
                        "# Hosts are defined in the environments that depend "
                        "on this one.\n")
            self.report.notes.append(
                "%s/hosts: created empty, so that Kayobe can load the "
                "inventory directory" % inventory)

        if not os.path.isdir(self._path(self.target_root)):
            # Nothing was moved. Do not create an empty directory, which git
            # would not track, or make other environments depend on it.
            self.report.notes.append("Nothing to move, so %s was not "
                                     "created" % target_env)
            return
        environment_file = self.target_root + "/.kayobe-environment"
        if target_env not in self._env_dirs("HEAD") and \
                not self._exists(environment_file):
            self._write(environment_file,
                        "---\n%s, to hold the site's changes to the base "
                        "configuration.\ndependencies: []\n" % CREATED_BY)
        for env in site_envs:
            self._add_dependency(env, target_env)
        if site_envs:
            self.report.notes.append(
                "The moved configuration applies only through the site "
                "environments now. Deployments with no environment, or "
                "with an environment from the baseline, no longer get it")
        else:
            self.report.notes.append(
                "Use the new environment from now on, for example with "
                "KAYOBE_ENVIRONMENT=%s" % target_env)
        if self.originals:
            # Stage only what was written, not other untracked files.
            # Exactly the paths written, even those .gitignore matches.
            self._git("--literal-pathspecs", "add", "-f", "--",
                      *sorted(self.originals))

    def _roll_back(self, failed=True):
        """Undo a migration that failed part way through, or a dry run."""
        if failed:
            LOG.error("Migration failed: restoring the Kayobe configuration")
        try:
            self._git("reset", "-q", "--", self.pathspec)
            self._git("checkout", "-q", "HEAD", "--", self.pathspec)
        except exception.Error as e:
            LOG.error("Could not restore the Kayobe configuration from git: "
                      "%s. Run 'git reset --hard' and 'git clean' on it to "
                      "restore it from the last commit", e)
            raise exception.Error("Migration failed and the Kayobe "
                                  "configuration could not be restored: "
                                  "it may be part migrated")
        for path, data in self.originals.items():
            if self._git("--literal-pathspecs", "ls-files", "--", path,
                         check=False).strip():
                continue  # Restored by checkout.
            full = self._path(path)
            if os.path.lexists(full):
                os.remove(full)
            if data is not None:
                with open(full, "wb") as f:
                    f.write(data)
            else:
                try:
                    os.removedirs(os.path.dirname(full))
                except OSError:
                    pass  # Not empty.


def create_from_baseline(config_path, baseline, shared_environment=None,
                         vault_password=None, site_environments=None,
                         dry_run=False):
    """Create an environment from site changes to the base configuration.

    :param config_path: Path to the Kayobe configuration, in a git
        repository.
    :param baseline: Git reference for the configuration the site is based
        on. Site changes are those since its merge base with HEAD.
    :param shared_environment: Name of the environment to move the changes
        into, which all site environments depend on. Defaults to one found
        from their dependencies, or the common prefix of the site
        environments followed by "-shared", or "site-shared".
    :param vault_password: Password to read variables files encrypted with
        Ansible Vault, which are never written decrypted.
    :param site_environments: Names of the site environments that get the
        moved configuration. Defaults to every committed environment that is
        not in the baseline.
    :param dry_run: Change nothing, and give the changes that would be made
        as a diff in the report.
    :returns: A MigrationReport.
    """
    return _Migration(config_path, baseline, shared_environment,
                      vault_password, site_environments, dry_run).run()
