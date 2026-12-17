"""compose.yaml: one command (`docker compose up -d --build --wait`) must bring the stack up from nothing.

Static checks, no Docker. Two services that build the same image tag are built in parallel and race ("already
exists"), so every tag has exactly one builder; the other services of that tag only reuse it, and never ask a
registry for it (the tag is local: it is not published anywhere). The same holds for compose.yaml merged with the
override file scripts/ci_clean_checkout.sh writes.
"""
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "ci_clean_checkout.sh"


class ComposeLoader(yaml.SafeLoader):
    """SafeLoader that reads compose's merge tags (!override, !reset) as plain values."""


def _plain(loader, suffix, node):
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node, deep=True)
    return loader.construct_scalar(node)


ComposeLoader.add_multi_constructor("!", _plain)


def base_services() -> dict:
    return yaml.load((ROOT / "compose.yaml").read_text(encoding="utf-8"), Loader=ComposeLoader)["services"]


def clean_checkout_services() -> dict:
    """compose.yaml merged (per service, key by key) with the override of the clean-checkout script."""
    m = re.search(r'^cat > "\$OVERRIDE" <<EOF\n(.*?)^EOF$', SCRIPT.read_text(encoding="utf-8"), re.M | re.S)
    assert m, "the script no longer writes its override from a heredoc"
    text = re.sub(r"\$\([^)]*\)", "1000", m.group(1)).replace("$IMAGE", "cc-image:test").replace("$PORT", "18000")
    override = yaml.load(text.replace("$CLONE", "/clone"), Loader=ComposeLoader)["services"]
    merged = {name: dict(s) for name, s in base_services().items()}
    for name, s in override.items():
        merged[name].update(s)
    return merged


@pytest.mark.parametrize("load", [base_services, clean_checkout_services])
def test_exactly_one_service_builds_each_image_tag(load):
    services = load()
    builders: dict[str, list[str]] = {}
    for name, s in services.items():
        if "build" in s:
            assert s.get("image"), f"{name} builds an untagged image"
            builders.setdefault(s["image"], []).append(name)
    assert builders and all(len(names) == 1 for names in builders.values()), builders
    assert services["api"]["image"] == services["worker"]["image"]
    assert builders[services["api"]["image"]] == ["api"]


@pytest.mark.parametrize("load", [base_services, clean_checkout_services])
def test_services_reusing_a_built_image_never_pull_it(load):
    services = load()
    built = {s["image"] for s in services.values() if "build" in s}
    reusing = [n for n, s in services.items() if "build" not in s and s["image"] in built]
    assert reusing == ["worker"]
    assert all(services[n].get("pull_policy") == "never" for n in reusing)


@pytest.mark.parametrize("service", ["api", "worker"])
def test_first_start_has_time_to_download_the_models(service):
    """--wait fails as soon as a service turns unhealthy: the first start downloads the search models."""
    assert base_services()[service]["healthcheck"]["start_period"] == "600s"


def test_clean_checkout_override_is_isolated():
    """Its own image tag and port; the app user is the caller's uid/gid."""
    services = clean_checkout_services()
    assert services["api"]["image"] == "cc-image:test"
    assert services["api"]["ports"] == ["127.0.0.1:18000:8000"]
    assert services["api"]["build"]["args"] == {"UID": "1000", "GID": "1000"}
