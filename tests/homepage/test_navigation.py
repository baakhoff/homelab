"""Offline checks of the public Homepage config, without contacting any listed URL."""

import re
from collections import Counter
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
LAB = ROOT / "clusters/lab"
HOMEPAGE = LAB / "homepage"
ANNOTATION = "gethomepage.dev/"
TABS = ("Everyday", "Ops")

# These chart and multi-document manifests carry Ingress annotations outside ingress.yaml.
EMBEDDED_INGRESSES = (
    "airflow/dbt-docs.yaml",
    "data/kafka-ui.yaml",
    "epicurus/helmrelease.yaml",
    "headlamp/helmrelease.yaml",
    "monitoring/helmrelease.yaml",
)


class HomepageLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        seen = set()
        for key, _ in node.value:
            if isinstance(key, yaml.ScalarNode) and key.value.startswith(ANNOTATION):
                assert key.value not in seen, f"Duplicate {key.value}: {key.start_mark}"
                seen.add(key.value)
        return super().construct_mapping(node, deep=deep)


def annotation_maps(value):
    if isinstance(value, dict):
        annotations = value.get("annotations")
        if isinstance(annotations, dict) and any(key.startswith(ANNOTATION) for key in annotations):
            yield {key.removeprefix(ANNOTATION): val for key, val in annotations.items() if key.startswith(ANNOTATION)}
        for child in value.values():
            yield from annotation_maps(child)
    elif isinstance(value, list):
        for child in value:
            yield from annotation_maps(child)


@pytest.fixture(scope="module")
def discovered():
    # Consider only public Ingress filenames and the known chart/multi-doc inputs.
    # Filter by name before reading; never glob and parse the cluster's YAML tree.
    paths = list(LAB.glob("*/*ingress*.y*ml")) + [LAB / p for p in EMBEDDED_INGRESSES]
    result = []
    for path in sorted(paths):
        relative = path.relative_to(LAB)
        if re.search(r"private|sops|secret|credential|password|token", str(relative), flags=re.I):
            continue
        for doc in yaml.load_all(path.read_text(), Loader=HomepageLoader):
            if not doc:
                continue
            if doc["kind"] == "Ingress":
                source = doc["metadata"]
            elif doc["kind"] == "HelmRelease":
                source = doc["spec"]["values"]
            else:
                continue
            result.extend((relative, ann) for ann in annotation_maps(source) if ann.get("enabled") == "true")
    return result


@pytest.fixture(scope="module")
def config():
    return yaml.safe_load((HOMEPAGE / "configmap.yaml").read_text())["data"]


def yaml_config(config, file):
    return yaml.safe_load(config[f"{file}.yaml"])


def grouped_entries(config, file):
    for group in yaml_config(config, file):
        ((name, entries),) = group.items()
        for entry in entries:
            ((item, value),) = entry.items()
            yield name, item, value


@pytest.fixture(scope="module")
def layout(config):
    return yaml_config(config, "settings")["layout"]


@pytest.fixture(scope="module")
def tiles(discovered, config):
    return [(ann["group"], ann["name"], ann) for _, ann in discovered] + list(grouped_entries(config, "services"))


def test_each_tab_has_four_nonempty_service_columns(layout, tiles):
    service_groups = {group for group, _, _ in tiles}
    for tab in TABS:
        columns = [name for name, options in layout.items() if options.get("tab") == tab and name in service_groups]
        assert len(columns) == 4, (tab, columns)
        assert all(layout[name].get("style", "column") == "column" for name in columns)


def test_related_destinations_are_grouped_together(tiles):
    # Representative moves, not a second service catalog. Includes chart annotations.
    groups = {name: group for group, name, _ in tiles}
    assert groups["Home Assistant"] == groups["epicurus"] == "Home"
    assert groups["Outline"] == groups["Paperless"] == "Library"
    assert groups["CloudBeaver"] == groups["ClickHouse"] == "Data"
    assert groups["Grafana"] == groups["Prometheus"] == "Monitoring"
    assert groups["Headlamp"] == groups["TrueNAS"] == "Platform"
    assert groups["Forgejo"] == groups["n8n"] == "Development"


def test_music_is_in_play_near_the_top_of_everyday_on_mobile(layout, tiles):
    assert {name: group for group, name, _ in tiles}["Music Assistant"] == "Play"
    everyday = [name for name, options in layout.items() if options.get("tab") == "Everyday"]
    assert everyday[:2] == ["Home", "Play"]


def test_tabs_preserve_order_and_original_groups(layout):
    assert tuple(dict.fromkeys(options.get("tab") for options in layout.values())) == TABS
    for tab, groups in [("Everyday", ("Home", "Tools", "Play")), ("Ops", ("Platform", "Data", "Elsewhere"))]:
        assert all(layout[group]["tab"] == tab for group in groups)


def test_all_public_groups_have_one_visible_tab(layout, tiles, config):
    groups = {group for group, _, _ in tiles} | {group for group, _, _ in grouped_entries(config, "bookmarks")}
    assert groups <= layout.keys(), f"Unplaced groups: {groups - layout.keys()}"
    assert not yaml_config(config, "settings").get("groupsInitiallyCollapsed")
    for group in groups:
        assert layout[group].get("tab") in TABS, group
        assert layout[group].get("header", True) and not layout[group].get("initiallyCollapsed"), group


def test_group_headings_all_have_mdi_icons(layout):
    missing = [
        group for group, options in layout.items()
        if not re.fullmatch(r"mdi-[a-z0-9-]+", options.get("icon") or "")
    ]
    assert not missing, f"Groups without an MDI heading icon: {', '.join(missing)}"


def test_bookmark_groups_do_not_shadow_service_groups(tiles, config):
    assert {group for group, _, _ in grouped_entries(config, "bookmarks")}.isdisjoint(group for group, _, _ in tiles)


def test_enabled_annotations_produce_unique_tiles(discovered, tiles):
    for path, ann in discovered:
        assert all(ann.get(key) for key in ("name", "group", "href")), path
    duplicates = {tile for tile, count in Counter((group, name) for group, name, _ in tiles).items() if count > 1}
    assert not duplicates


def test_ops_bookmarks_stay_in_a_compact_row_below_the_service_columns(layout, tiles, config):
    bookmarks = list(grouped_entries(config, "bookmarks"))
    assert [(group, name) for group, name, _ in bookmarks] == [("Elsewhere", "Repo"), ("Elsewhere", "Heartbeat")]
    assert all(len(value) == 1 and value[0].get("href") for _, _, value in bookmarks)
    assert (layout["Elsewhere"].get("style"), layout["Elsewhere"].get("columns")) == ("row", 2)
    ops_groups = [group for group, options in layout.items() if options["tab"] == "Ops"]
    assert ops_groups.index("Elsewhere") > max(ops_groups.index(group) for group, _, _ in tiles if group in ops_groups)


def test_dashboard_uses_native_hairline_cards(config):
    settings = yaml_config(config, "settings")
    assert settings.get("cardStyle") == "hairline"


def test_dashboard_css_has_local_focus_and_reduced_motion_rules(config):
    css = config["custom.css"]
    assert re.search(r":focus-visible\b[^{}]*\{[^{}]*\boutline\s*:", css)
    assert re.search(r"@media\s*\(prefers-reduced-motion:\s*reduce\)\s*\{[^{}]*\{[^{}]*\btransition\s*:\s*none\b", css)
    assert not re.search(r"@import\b|\burl\s*\(", css, flags=re.I)
    assert not config["custom.js"].strip()


def test_all_configmap_keys_are_mounted_via_subpath(config):
    with (HOMEPAGE / "deployment.yaml").open() as stream:
        deployment = next(doc for doc in yaml.safe_load_all(stream) if doc["kind"] == "Deployment")
    pod = deployment["spec"]["template"]["spec"]
    container = next(c for c in pod["containers"] if c["name"] == "homepage")
    configmap = next(vol["name"] for vol in pod["volumes"] if vol.get("configMap", {}).get("name") == "homepage")
    mounts = [(m["subPath"], m["mountPath"]) for m in container["volumeMounts"] if m["name"] == configmap]
    assert sorted(mounts) == sorted((key, f"/app/config/{key}") for key in config)


def test_search_quicklaunch_and_status_widgets_remain_enabled(config):
    settings = yaml_config(config, "settings")
    assert settings["statusStyle"] == "dot"
    assert settings["quicklaunch"]["searchDescriptions"] and settings["quicklaunch"]["hideVisitURL"]
    widgets = {key: value for row in yaml_config(config, "widgets") for key, value in row.items()}
    assert (widgets["search"]["provider"], widgets["search"]["target"]) == ("duckduckgo", "_blank")
    for level in ("cluster", "nodes"):
        assert all(widgets["kubernetes"][level][key] for key in ("show", "cpu", "memory", "showLabel"))
    assert yaml_config(config, "kubernetes") == {"mode": "cluster", "ingress": True}


def test_manual_tiles_keep_their_link_and_ping_behavior(config):
    manual = {name: (group, tile) for group, name, tile in grouped_entries(config, "services")}
    group, minecraft = manual["Minecraft"]
    assert group == "Play" and "href" not in minecraft
    assert minecraft["widget"]["type"] == "minecraft" and minecraft["widget"]["url"].startswith("udp://")
    group, truenas = manual["TrueNAS"]
    assert group == "Platform" and truenas["href"].startswith("https://")
    assert not {"widget", "ping", "siteMonitor"} & truenas.keys()
