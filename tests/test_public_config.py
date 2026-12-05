"""The public face of the provider work: the example config, the untracked personal config, and where Groq is named."""

import re
import subprocess
from pathlib import Path

import pytest

from pia.config import ConfigError
from pia.intel.usage import ModelConfig
from pia.llm.registry import PRESETS

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = (ROOT / "config" / "models.example.toml").read_text(encoding="utf-8")
BLOCK = re.compile(r"# >>> BLOCK (\w+)\n(.*?)# <<< END\n", re.S)
PROVIDER_BLOCKS = [name for name, _ in BLOCK.findall(EXAMPLE) if name != "common"]


def uncomment(body: str) -> str:
    return "\n".join(line[2:] if line.startswith("# ") else line.lstrip("#") for line in body.splitlines()) + "\n"


def blocks() -> dict[str, str]:
    return {name: uncomment(body) for name, body in BLOCK.findall(EXAMPLE)}


def test_the_example_covers_all_ten_presets_and_every_block_is_commented_out():
    assert sorted(PROVIDER_BLOCKS) == sorted(n for n in PRESETS if n != "fake")
    active = [line for line in EXAMPLE.splitlines() if line.strip() and not line.lstrip().startswith("#")]
    assert active == []  # no default provider for a new user


def test_an_untouched_copy_of_the_example_leaves_models_off_and_says_how_to_choose(tmp_path):
    path = tmp_path / "models.toml"
    path.write_text(EXAMPLE, encoding="utf-8")
    with pytest.raises(ConfigError, match="uncomment one provider block"):
        ModelConfig.load(path)


@pytest.mark.parametrize("name", PROVIDER_BLOCKS)
def test_uncommenting_a_block_gives_a_loadable_config_whose_tasks_all_resolve_to_that_provider(name, tmp_path):
    text = blocks()["common"] + blocks()[name]
    path = tmp_path / "models.toml"
    path.write_text(text, encoding="utf-8")
    config = ModelConfig.load(path)
    for task in ("assess", "brief", "extract", "source_eval"):
        assert config.resolve(config.model_for(task)).provider == name
    assert config.jev_enabled is False
    spec = config.registry.providers[name]
    assert config.task_providers() == [name]
    if name == "groq":
        assert config.unpriced_models() == []  # the owner's provider ships with prices
    elif not spec.local:
        assert config.unpriced_models()  # honest: no invented prices; the doctor and System page say so


def test_each_block_is_labelled_verified_or_not_in_line_with_the_presets():
    for match in re.finditer(r"((?:#[^\n]*\n)+)# >>> BLOCK (\w+)\n", EXAMPLE):
        header, name = match.group(1), match.group(2)
        if name == "common":
            continue
        if PRESETS[name].verified:
            assert "(verified by the maintainer)" in header, name
        else:
            assert "not verified by the maintainer" in header, name


def test_the_example_names_each_providers_key_variable():
    for name in PROVIDER_BLOCKS:
        key = PRESETS[name].key_env
        if key:
            assert key in re.search(rf"((?:#[^\n]*\n)+)# >>> BLOCK {name}\n", EXAMPLE).group(1), name
    env_example = (ROOT / ".env.example").read_text(encoding="utf-8")
    for spec in PRESETS.values():
        if spec.key_env:
            assert spec.key_env in env_example


def test_the_personal_models_file_is_untracked_and_git_ignored_but_the_example_is_committed():
    tracked = subprocess.run(["git", "ls-files", "config/models.toml", "config/models.example.toml"], cwd=ROOT, capture_output=True, text=True).stdout.split()
    assert tracked == ["config/models.example.toml"]
    ignored = subprocess.run(["git", "check-ignore", "config/models.toml"], cwd=ROOT, capture_output=True, text=True).stdout.split()
    assert ignored == ["config/models.toml"]


# Where "groq" may appear in src/: the presets and built-in defaults, the compatibility surfaces (the GroqClient alias, the
# groq_key property, the key helpers the benchmarks use), and the v1 import's honest label for old rows.
GROQ_MAY_BE_NAMED = {
    "src/pia/llm/registry.py", "src/pia/intel/usage.py", "src/pia/llm/openai_compat.py", "src/pia/llm/client.py",
    "src/pia/worker.py", "src/pia/config.py", "src/pia/store/legacy.py",
    "src/pia/doctor.py",  # until the per-provider doctor (P7) replaces its Groq-only checks
}


def test_groq_is_named_in_src_only_where_it_must_be():
    offenders = []
    for path in sorted((ROOT / "src").rglob("*")):
        if path.suffix in (".py", ".js", ".html", ".css") and "groq" in path.read_text(encoding="utf-8", errors="ignore").lower():
            relative = path.relative_to(ROOT).as_posix()
            if relative not in GROQ_MAY_BE_NAMED:
                offenders.append(relative)
    assert offenders == []


def test_the_legacy_fallback_defaults_are_groqs_and_priced():
    config = ModelConfig.load(ROOT / "config" / "no-such-file.toml")
    assert config.from_file is False and config.unpriced_models() == []
    assert {config.provider(model) for model in config.tasks.values()} == {"groq"}
