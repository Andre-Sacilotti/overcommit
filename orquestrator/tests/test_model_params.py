"""Testes dos parametros de runtime dos modelos (sem GPU/FastAPI).

Cobrem parse dos flags, validacao, patch textual do YAML (preservando o resto),
backup, baseline imutavel e reset.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
import yaml

from orq.model_params import (
    CTX_MAX,
    CTX_MIN,
    PROFILE_CTX_MAX,
    ParamError,
    apply_config_updates,
    apply_values_to_model,
    backup_config,
    baseline_differences,
    baseline_snapshot,
    create_baseline,
    default_baseline_path,
    extract_model_params,
    load_baseline,
    patch_config_text,
    patch_profile_text,
    reset_config_to_baseline,
    reset_updates_from_baseline,
    validate_split,
    validate_updates,
)

CONFIG_TEXT = """# comentario de topo: nao pode sumir
listen: {host: 127.0.0.1, port: 8080}
state_dir: ~/.local/state/orquestrator

policy:
  idle_grace_s: 20       # comentario da policy
  max_hold_s: 600

models:
  llama:
    tier: root
    port: 18101
    cmd:
      - /usr/bin/llama
      - serve
      - -ngl
      - "99"
      - -ts
      - "9.5,12.5"
      - -fa
      - "on"
      - -ctk
      - q8_0
      - -ctv
      - q8_0
      - -c
      - 65536        # inline comment do contexto
  writer2:
    tier: worker
    port: 18102
    cmd:
      - /usr/bin/llama
      - serve
      - -ts
      - "10,12"
      - -ctk
      - q4_0
      - -ctv
      - q4_0
      - -c
      - "80000"
  strata:
    tier: worker
    port: 18103
    cmd:
      - /usr/bin/strata
      - serve
      - --profile
      - p.json
"""


def models_of(text: str = CONFIG_TEXT) -> dict:
    return (yaml.safe_load(text) or {})["models"]


def write_config(tmp_path: Path, text: str = CONFIG_TEXT) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(text)
    return path


def write_coder_profile(tmp_path: Path, ctx: int = 131072,
                        name: str = "profiles/coder.json") -> Path:
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "exe": "component:strata-engine",
        "args": [
            "--pack", "/packs/coder",
            "--max-context", str(ctx),
            "--kv", "int8",
            "--kv-resident", "32768",
        ],
        "cwd": "/tmp",
        "model_name": "qwen3.8-flash-next-coder-iq1_m",
        "port": 18102,
        "gpu": [0, 1],
    }
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    return path


def coder_config(profile_path: Path) -> str:
    return f"""# config com coder/Strata
models:
  coder:
    tier: worker
    port: 18102
    served_name: qwen3.8-flash-next-coder-iq1_m
    cmd:
      - /usr/bin/strata
      - serve
      - --profile
      - {profile_path}
      - --engine
      - strata
      - --port
      - "{{port}}"
      - --parallel
      - "1"
    # nada de `c N`: o strata serve 0.2.6 nao aceita
  llama:
    tier: root
    port: 18101
    cmd:
      - /usr/bin/llama
      - serve
      - -c
      - "65536"
"""


# ---------------------------------------------------------------------------
# parse
# ---------------------------------------------------------------------------
def test_extract_values_and_support():
    models = models_of()
    llama = extract_model_params(models["llama"])
    assert llama["values"] == {"split": "9.5,12.5", "ctk": "q8_0", "ctv": "q8_0", "ctx": 65536}
    assert all(llama["supports"].values())
    assert llama["readonly"] == {"ngl": "99", "fa": "on"}

    strata = extract_model_params(models["strata"])
    assert strata["values"] == {"split": None, "ctk": None, "ctv": None, "ctx": None}
    assert not any(strata["supports"].values())
    assert strata["readonly"] == {}


def test_snapshot_has_only_editable_fields():
    snap = baseline_snapshot(models_of())
    assert snap["llama"] == {"split": "9.5,12.5", "ctk": "q8_0", "ctv": "q8_0", "ctx": 65536}
    assert snap["writer2"]["ctx"] == 80000
    assert snap["strata"] == {}


# ---------------------------------------------------------------------------
# validacao
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("raw,expected", [
    ("9.5,12.5", "9.5,12.5"),
    ("9.5, 12.5", "9.5,12.5"),
    ("10,12", "10,12"),
    (".5,1", "0.5,1"),
    ("0,24", "0,24"),
    ("24", "24"),
])
def test_split_valid(raw, expected):
    assert validate_split(raw) == expected


@pytest.mark.parametrize("raw", [
    "", "  ", "a,b", "9.5,-1", "-1,3", "0,0", "0", "1,,2", ",1", "nan,1",
    "inf,1", "1,2,3,4,5,6,7,8,9",
])
def test_split_invalid(raw):
    with pytest.raises(ParamError):
        validate_split(raw)


def test_validate_updates_accepts_and_normalizes():
    models = models_of()
    out = validate_updates({
        "llama": {"split": "9,13", "ctx": "70000"},
        "writer2": {"ctk": "Q8_0", "ctv": "f16", "ctx": 9000},
    }, models)
    assert out["llama"] == {"split": "9,13", "ctx": 70000}
    assert out["writer2"] == {"ctk": "q8_0", "ctv": "f16", "ctx": 9000}


@pytest.mark.parametrize("updates,needle", [
    ({}, "nenhuma alteracao"),
    ({"naoexiste": {"ctx": 9000}}, "modelo desconhecido"),
    ({"llama": {}}, "ao menos um campo"),
    ({"llama": {"foo": 1}}, "campo"),
    ({"llama": {"ctx": CTX_MIN - 1}}, "fora da faixa"),
    ({"llama": {"ctx": CTX_MAX + 1}}, "fora da faixa"),
    ({"llama": {"ctx": 1.5}}, "inteiro"),
    ({"llama": {"ctx": True}}, "inteiro"),
    ({"llama": {"ctk": "q3_k"}}, "invalido"),
    ({"llama": {"split": "x,2"}}, "split"),
    ({"strata": {"ctx": 9000}}, "nao usa -c"),
    ({"strata": {"split": "9,13"}}, "nao usa -ts"),
])
def test_validate_updates_rejects(updates, needle):
    with pytest.raises(ParamError, match=needle):
        validate_updates(updates, models_of())


# ---------------------------------------------------------------------------
# patch textual
# ---------------------------------------------------------------------------
def test_patch_preserves_comments_and_the_rest():
    text = CONFIG_TEXT
    new = patch_config_text(text, {
        "llama": {"split": "9,13", "ctk": "q4_0", "ctv": "q4_0", "ctx": 70000},
    })
    assert "# comentario de topo: nao pode sumir" in new
    assert "# comentario da policy" in new
    assert "# inline comment do contexto" in new
    assert '"9,13"' in new and "      - 70000" in new
    old_data = yaml.safe_load(text)
    new_data = yaml.safe_load(new)
    assert new_data["listen"] == old_data["listen"]
    assert new_data["state_dir"] == old_data["state_dir"]
    assert new_data["policy"] == old_data["policy"]
    assert new_data["models"]["writer2"] == old_data["models"]["writer2"]
    assert new_data["models"]["strata"] == old_data["models"]["strata"]
    assert new_data["models"]["llama"]["cmd"][5] == "9,13"  # -ts preserva as aspas
    assert new_data["models"]["llama"]["cmd"][-1] == 70000
    # unico diff textual: as linhas dos valores alterados
    old_lines, new_lines = text.splitlines(), new.splitlines()
    assert len(old_lines) == len(new_lines)
    changed = [(i, a, b) for i, (a, b) in enumerate(zip(old_lines, new_lines)) if a != b]
    assert len(changed) == 4, changed


def test_patch_rejects_missing_flag_and_bad_yaml():
    text = CONFIG_TEXT.replace("      - -ts\n      - \"9.5,12.5\"\n", "", 1)
    with pytest.raises(ParamError, match="-ts"):
        patch_config_text(text, {"llama": {"split": "9,13"}})
    with pytest.raises(ParamError):
        patch_config_text("models: [\n", {"llama": {"ctx": 9000}})


def test_patch_unquoted_value_and_inline_comment():
    text = CONFIG_TEXT
    new = patch_config_text(text, {"llama": {"ctx": 70000}})
    assert '      - 70000        # inline comment do contexto\n' in new
    assert "# inline comment do contexto" in new


# ---------------------------------------------------------------------------
# apply/backup
# ---------------------------------------------------------------------------
def test_apply_writes_backup_and_is_atomic(tmp_path):
    cfg = write_config(tmp_path)
    original = cfg.read_text()
    result = apply_config_updates(cfg, {"writer2": {"ctx": 9000, "split": "8,14"}})
    backup = Path(result["backup"])
    assert backup.exists() and backup.parent == tmp_path
    assert backup.name.startswith("config.yaml.bak-modelparams-")
    assert backup.read_text() == original
    data = yaml.safe_load(cfg.read_text())
    assert data["models"]["writer2"]["cmd"][
        data["models"]["writer2"]["cmd"].index("-c") + 1] == "9000"
    assert data["models"]["llama"] == yaml.safe_load(original)["models"]["llama"]
    assert not list(tmp_path.glob("*.tmp-*"))


def test_apply_does_not_backup_on_validation_error(tmp_path):
    cfg = write_config(tmp_path)
    original = cfg.read_text()
    with pytest.raises(ParamError):
        apply_config_updates(cfg, {"llama": {"ctx": 10}})
    assert cfg.read_text() == original
    assert not list(tmp_path.glob("config.yaml.bak-modelparams-*"))


def test_backup_collision_gets_unique_name(tmp_path):
    cfg = write_config(tmp_path)
    a = backup_config(cfg)
    b = backup_config(cfg)
    assert a != b and a.exists() and b.exists()


# ---------------------------------------------------------------------------
# baseline/reset
# ---------------------------------------------------------------------------
def test_baseline_is_immutable_and_reset_only_four_flags(tmp_path):
    cfg = write_config(tmp_path)
    baseline_path = default_baseline_path(cfg)
    created = create_baseline(cfg, baseline_path)
    assert created["models"]["llama"]["ctx"] == 65536
    assert created["source_sha256"] == hashlib.sha256(cfg.read_bytes()).hexdigest()
    assert baseline_path.exists()
    assert (baseline_path.stat().st_mode & 0o777) == 0o444
    before = hashlib.sha256(baseline_path.read_bytes()).hexdigest()

    apply_config_updates(cfg, {
        "llama": {"split": "9,13", "ctk": "q4_0", "ctv": "q4_0", "ctx": 90000},
        "writer2": {"ctx": 70000},
    })
    changed = yaml.safe_load(cfg.read_text())
    assert changed["models"]["llama"]["cmd"][
        changed["models"]["llama"]["cmd"].index("-ngl") + 1] == "99"
    assert changed["models"]["llama"]["cmd"][
        changed["models"]["llama"]["cmd"].index("-fa") + 1] == "on"

    result = reset_config_to_baseline(cfg, baseline_path)
    assert set(result["changed"]) == {"llama", "writer2"}
    restored = yaml.safe_load(cfg.read_text())
    original = yaml.safe_load(CONFIG_TEXT)
    assert restored["models"]["llama"] == original["models"]["llama"]
    assert restored["models"]["writer2"] == original["models"]["writer2"]
    assert restored["models"]["strata"] == original["models"]["strata"]
    assert restored["policy"] == original["policy"]
    assert "# inline comment do contexto" in cfg.read_text()
    assert hashlib.sha256(baseline_path.read_bytes()).hexdigest() == before
    assert (baseline_path.stat().st_mode & 0o777) == 0o444


def test_reset_single_model_keeps_other_changes(tmp_path):
    cfg = write_config(tmp_path)
    baseline_path = default_baseline_path(cfg)
    create_baseline(cfg, baseline_path)
    apply_config_updates(cfg, {"llama": {"ctx": 70000}, "writer2": {"ctx": 9000}})
    reset_config_to_baseline(cfg, baseline_path, only=["llama"])
    data = yaml.safe_load(cfg.read_text())
    llama = data["models"]["llama"]["cmd"]
    writer2 = data["models"]["writer2"]["cmd"]
    assert int(llama[llama.index("-c") + 1]) == 65536
    assert writer2[writer2.index("-c") + 1] == "9000"


def test_reset_skips_fields_the_model_no_longer_supports():
    models = models_of()
    baseline = {"version": 1, "models": {
        "strata": {"ctx": 8192, "split": "9,13"},
        "llama": {"ctx": 65536},
        "writer2": {},
    }}
    updates, skipped = reset_updates_from_baseline(baseline, models)
    assert updates == {}
    assert {s.get("field") for s in skipped} == {"ctx", "split"}


def test_reset_missing_baseline_raises(tmp_path):
    cfg = write_config(tmp_path)
    with pytest.raises(ParamError, match="baseline"):
        reset_config_to_baseline(cfg, tmp_path / "nao-existe.json")


def test_baseline_does_not_overwrite_without_force(tmp_path):
    cfg = write_config(tmp_path)
    baseline_path = default_baseline_path(cfg)
    first = create_baseline(cfg, baseline_path)
    with pytest.raises(ParamError, match="ja existe"):
        create_baseline(cfg, baseline_path)
    second = create_baseline(cfg, baseline_path, force=True)
    assert second["version"] == 1
    assert load_baseline(baseline_path)["created_at"] == second["created_at"]
    assert first["source_sha256"] == second["source_sha256"]


def test_baseline_differences(tmp_path):
    models = models_of()
    snap = {"version": 1, "models": baseline_snapshot(models)}
    diffs = baseline_differences(snap, models)
    assert all(v == [] for v in diffs.values())
    models["llama"]["cmd"][models["llama"]["cmd"].index("-c") + 1] = "9000"
    diffs = baseline_differences(snap, models)
    assert diffs["llama"] == ["ctx"]
    assert diffs["writer2"] == []


# ---------------------------------------------------------------------------
# coder/Strata: ctx no profile (--max-context)
# ---------------------------------------------------------------------------
def test_coder_ctx_comes_from_profile(tmp_path):
    profile = write_coder_profile(tmp_path)
    cfg = write_config(tmp_path, coder_config(profile))
    models = yaml.safe_load(cfg.read_text())["models"]
    coder = extract_model_params(models["coder"], config_dir=tmp_path)
    assert coder["values"]["ctx"] == 131072
    assert coder["supports"] == {"split": False, "ctk": False, "ctv": False, "ctx": True}
    assert coder["ctx_source"]["kind"] == "profile"
    assert coder["ctx_source"]["display_path"] == "profiles/coder.json"
    assert coder["ctx_source"]["flag"] == "--max-context"
    assert coder["ctx_limits"] == {"ctx_min": 1024, "ctx_max": PROFILE_CTX_MAX}
    assert coder["warnings"] == []


def test_coder_legacy_c_argument_is_a_warning(tmp_path):
    profile = write_coder_profile(tmp_path)
    text = coder_config(profile).replace(
        '      - "1"\n', '      - "1"\n      - c\n      - "230000"\n')
    models = yaml.safe_load(text)["models"]
    data = extract_model_params(models["coder"], config_dir=tmp_path)
    assert data["values"]["ctx"] == 131072          # o c N nao e o ctx efetivo
    assert any("c 230000" in w and "nao aceita" in w for w in data["warnings"])


def test_patch_profile_changes_only_max_context(tmp_path):
    profile = write_coder_profile(tmp_path)
    old_text = profile.read_text()
    new_text = patch_profile_text(old_text, 140000, profile)
    old = json.loads(old_text)
    new = json.loads(new_text)
    assert new["args"][new["args"].index("--max-context") + 1] == "140000"
    assert new["args"] != old["args"]
    for key in old:
        if key != "args":
            assert new[key] == old[key]
    def mask(data):
        ctx_idx = data["args"].index("--max-context") + 1
        return {**data, "args": [
            ("CTX" if i == ctx_idx else x) for i, x in enumerate(data["args"])]}

    assert mask(old) == mask(new)
    # o layout do JSON fica intacto: so a linha/token do valor muda
    changed = [(a, b) for a, b in zip(old_text.splitlines(), new_text.splitlines())
               if a != b]
    assert len(changed) == 1, changed
    assert changed[0][0].strip() == '"131072",'
    assert changed[0][1].strip() == '"140000",'


def test_profile_ctx_validation_bounds_and_no_config_write(tmp_path):
    profile = write_coder_profile(tmp_path)
    cfg = write_config(tmp_path, coder_config(profile))
    original_cfg = cfg.read_text()
    with pytest.raises(ParamError, match="fora da faixa"):
        apply_config_updates(cfg, {"coder": {"ctx": 1023}})
    with pytest.raises(ParamError, match="fora da faixa"):
        apply_config_updates(cfg, {"coder": {"ctx": PROFILE_CTX_MAX + 1}})
    assert cfg.read_text() == original_cfg
    assert not list(tmp_path.glob("profiles/*.bak-modelparams-*"))

    result = apply_config_updates(cfg, {"coder": {"ctx": PROFILE_CTX_MAX}})
    assert result["changed"]["coder"]["ctx"] == PROFILE_CTX_MAX
    assert result["config_changed"] == {}
    assert result["profile_changed"]["coder"]["ctx"] == PROFILE_CTX_MAX
    assert cfg.read_text() == original_cfg           # nenhum `-c` inventado
    data = yaml.safe_load(cfg.read_text())
    assert "-c" not in data["models"]["coder"]["cmd"]
    assert json.loads(profile.read_text())["args"][
        json.loads(profile.read_text())["args"].index("--max-context") + 1] == str(PROFILE_CTX_MAX)
    backup = Path(result["backup"])
    assert backup.parent == profile.parent
    assert backup.name.startswith("coder.json.bak-modelparams-")
    assert json.loads(backup.read_text())["args"][
        json.loads(backup.read_text())["args"].index("--max-context") + 1] == "131072"


def test_coder_profile_baseline_and_reset(tmp_path):
    profile = write_coder_profile(tmp_path)
    cfg = write_config(tmp_path, coder_config(profile))
    baseline_path = default_baseline_path(cfg)
    rec = create_baseline(cfg, baseline_path)
    assert rec["models"]["coder"] == {"ctx": 131072}
    assert rec["profiles"]["coder"]["flag"] == "--max-context"
    assert rec["profiles"]["coder"]["sha256"] == hashlib.sha256(profile.read_bytes()).hexdigest()
    assert rec["profiles"]["coder"]["mtime_ns"] == profile.stat().st_mtime_ns
    before = baseline_path.read_bytes()

    apply_config_updates(cfg, {"coder": {"ctx": 150000}})
    models = yaml.safe_load(cfg.read_text())["models"]
    assert baseline_differences(load_baseline(baseline_path), models,
                                config_dir=tmp_path)["coder"] == ["ctx"]
    cfg_before_reset = cfg.read_text()
    result = reset_config_to_baseline(cfg, baseline_path, only=["coder"])
    assert result["changed"]["coder"]["ctx"] == 131072
    assert cfg.read_text() == cfg_before_reset       # reset nao toca no YAML
    assert json.loads(profile.read_text())["args"][
        json.loads(profile.read_text())["args"].index("--max-context") + 1] == "131072"
    assert baseline_path.read_bytes() == before


def test_mixed_config_and_profile_apply_is_transactional(tmp_path):
    profile = write_coder_profile(tmp_path)
    cfg = write_config(tmp_path, coder_config(profile))
    baseline_path = default_baseline_path(cfg)
    create_baseline(cfg, baseline_path)
    result = apply_config_updates(cfg, {
        "coder": {"ctx": 140000},
        "llama": {"ctx": 70000},
    })
    assert set(result["changed"]) == {"coder", "llama"}
    assert result["config_changed"] == {"llama": {"ctx": 70000}}
    assert set(result["profile_changed"]) == {"coder"}
    assert len(result["backups"]) == 2
    assert all(Path(b).exists() for b in result["backups"])
    data = yaml.safe_load(cfg.read_text())["models"]
    assert int(data["llama"]["cmd"][data["llama"]["cmd"].index("-c") + 1]) == 70000
    assert "--max-context" in json.loads(profile.read_text())["args"]
    assert json.loads(profile.read_text())["args"][
        json.loads(profile.read_text())["args"].index("--max-context") + 1] == "140000"

    reset = reset_config_to_baseline(cfg, baseline_path)
    assert set(reset["changed"]) == {"coder", "llama"}
    data = yaml.safe_load(cfg.read_text())["models"]
    assert int(data["llama"]["cmd"][data["llama"]["cmd"].index("-c") + 1]) == 65536
    assert json.loads(profile.read_text())["args"][
        json.loads(profile.read_text())["args"].index("--max-context") + 1] == "131072"


def test_apply_values_to_model_keeps_profile_ctx_in_memory(tmp_path):
    profile = write_coder_profile(tmp_path)
    models = yaml.safe_load(coder_config(profile))["models"]
    new = apply_values_to_model(models["coder"], {"ctx": 145000}, config_dir=tmp_path)
    assert "-c" not in new["cmd"]
    assert new["param_overrides"]["ctx"] == 145000
    assert extract_model_params(new, config_dir=tmp_path)["values"]["ctx"] == 145000
    assert extract_model_params(models["coder"], config_dir=tmp_path)["values"]["ctx"] == 131072
