"""SP-04 req. 4–8 — GGUF token table, boundaries, mmproj rules, transformers configs."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from hf_analyst.models import FileEntry
from hf_analyst.scanner import (
    GGUF_QUANT_RE,
    WEIGHT_EXTENSIONS,
    _annotate_quant_fields,
    detect_quants,
)

# The requirement-4 table, hardcoded so the test stays independent of the impl.
REQUIRED_TOKENS = (
    "IQ1_S", "IQ1_M", "IQ2_XXS", "IQ2_XS", "IQ2_S", "IQ2_M",
    "IQ3_XXS", "IQ3_XS", "IQ3_S", "IQ3_M", "IQ4_NL", "IQ4_XS",
    "Q2_K_S", "Q2_K", "Q3_K_S", "Q3_K_M", "Q3_K_L",
    "Q4_0", "Q4_1", "Q4_K_S", "Q4_K_M", "Q5_0", "Q5_1", "Q5_K_S", "Q5_K_M",
    "Q6_K", "Q8_0", "Q8_K", "MXFP4", "TQ1_0", "TQ2_0", "F32", "F16", "BF16", "FP8",
)


def fe(rel: str, size: int = 10) -> FileEntry:
    return FileEntry(rel_path=rel, size=size)


# --------------------------------------------------------------------------- #
# req. 4 — the token table, case-insensitivity and canonical labels
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("token", REQUIRED_TOKENS)
def test_every_required_token_is_detected(token, tmp_path):
    files = [fe(f"llama-{token}-00001-of-00002.gguf")]
    labels, primary = detect_quants(files, tmp_path)
    assert labels == [token]
    assert primary == token


@pytest.mark.parametrize("token", ["iq2_xxs", "q4_k_m", "bf16", "mxfp4"])
def test_lowercase_filenames_map_to_canonical_labels(token, tmp_path):
    files = [fe(f"model-{token}.gguf")]
    labels, _ = detect_quants(files, tmp_path)
    assert labels == [token.upper()]


def test_regex_alternation_is_longest_first():
    # req. 4: "longest match first (Q4_K_M before Q4_K before Q4)" — check the
    # compiled alternation orders its tokens by decreasing length.
    pattern = GGUF_QUANT_RE.pattern
    body = pattern.split("(", 1)[1].split(")", 1)[0]
    lengths = [len(tok) for tok in body.split("|")]
    assert lengths == sorted(lengths, reverse=True)


def test_xl_suffix_tolerated_canonical_label_is_the_token(tmp_path):
    # live-cache shape: "…-UD-Q8_K_XL.gguf" → canonical label Q8_K (req. 4 note)
    labels, primary = detect_quants([fe("medgemma-it-UD-Q8_K_XL.gguf", size=5)], tmp_path)
    assert (labels, primary) == (["Q8_K"], "Q8_K")


@pytest.mark.parametrize(
    "name",
    ["BF16X.gguf", "llama-3-8b.gguf", "Qwen4-model.safetensors", "q2_kx.gguf", "F160.gguf"],
)
def test_no_false_positives_on_partial_words(name, tmp_path):
    annotated = _annotate_quant_fields([fe(name)])
    assert annotated[0].quant is None


# --------------------------------------------------------------------------- #
# req. 8 — weight extensions
# --------------------------------------------------------------------------- #
def test_weight_extension_list_matches_spec():
    assert set(WEIGHT_EXTENSIONS) == {
        ".safetensors", ".bin", ".gguf", ".pt", ".pth", ".onnx", ".h5", ".msgpack", ".ot",
    }


@pytest.mark.parametrize("ext", WEIGHT_EXTENSIONS)
def test_every_spec_extension_counts_as_weight(ext, tmp_path):
    annotated = _annotate_quant_fields([fe(f"model{ext}")])
    assert annotated[0].is_weight is True


@pytest.mark.parametrize("name", ["README.md", "config.json", "tokenizer.txt", "notes.tex"])
def test_non_weight_extensions(name, tmp_path):
    annotated = _annotate_quant_fields([fe(name)])
    assert annotated[0].is_weight is False


# --------------------------------------------------------------------------- #
# req. 5 — mmproj handling
# --------------------------------------------------------------------------- #
def test_mmproj_recorded_per_file_but_excluded_from_model_list(tmp_path):
    files = [fe("Q8_0/a-Q8_0-00001-of-00002.gguf", size=96), fe("mmproj-BF16.gguf", size=8)]
    labels, primary = detect_quants(files, tmp_path)
    assert labels == ["Q8_0"]          # BF16 excluded: non-mmproj weights exist
    assert primary == "Q8_0"

    annotated = _annotate_quant_fields(files)
    by_rel = {f.rel_path: f for f in annotated}
    assert by_rel["mmproj-BF16.gguf"].quant == "BF16"   # still recorded per-file
    assert by_rel["mmproj-BF16.gguf"].is_weight is True
    # inputs untouched (FileEntry frozen; annotation produces copies — ADL-20)
    assert files[1].quant is None and files[1].is_weight is False


def test_mmproj_only_model_keeps_its_label(tmp_path):
    labels, primary = detect_quants([fe("mmproj-BF16.gguf", size=8)], tmp_path)
    assert (labels, primary) == (["BF16"], "BF16")


# --------------------------------------------------------------------------- #
# req. 6 — transformers config.json labels
# --------------------------------------------------------------------------- #
def _model_with_config(tmp_path: Path, name: str = "cfg", commits: dict[str, str | None] | None = None):
    d = tmp_path / f"models--acme--{name}"
    for commit, text in (commits or {"c1": None}).items():
        sd = d / "snapshots" / commit
        sd.mkdir(parents=True)
        if text is not None:
            (sd / "config.json").write_text(text)
    return d


QUANT_METHOD_CASES = [
    ({"quantization_config": {"quant_method": "awq"}}, "AWQ"),
    ({"quantization_config": {"quant_method": "gptq", "bits": 4}}, "GPTQ-4bit"),
    ({"quantization_config": {"quant_method": "gptq", "bits": 8}}, "GPTQ-8bit"),
    ({"quantization_config": {"quant_method": "bitsandbytes", "load_in_4bit": True}}, "BNB-4bit"),
    ({"quantization_config": {"quant_method": "bitsandbytes", "load_in_8bit": True}}, "BNB-8bit"),
    ({"quantization_config": {"quant_method": "fp8"}}, "FP8"),
    ({"quantization_config": {"quant_method": "compressed-tensors"}}, "COMPRESSED"),
    ({"quantization_config": {"quant_method": "mxfp4"}}, "MXFP4"),
    ({"quantization_config": {"quant_method": "exl2"}}, "EXL2"),
    ({"quantization_config": {"quant_method": "hqq"}}, "HQQ"),
    # unknown method falls back to the dtype keys
    ({"quantization_config": {"quant_method": "auto-round"}, "torch_dtype": "bfloat16"}, "BF16"),
    # dtype spellings, both keys
    ({"torch_dtype": "float16"}, "FP16"),
    ({"dtype": "float32"}, "FP32"),
]


@pytest.mark.parametrize("config_obj,expected", QUANT_METHOD_CASES)
def test_transformers_labels(config_obj, expected, tmp_path):
    d = _model_with_config(tmp_path, commits={"c1": json.dumps(config_obj)})
    labels, primary = detect_quants([fe("model.safetensors", size=100)], d)
    assert labels == [expected]
    assert primary == expected  # no per-file GGUF tokens → the config label is primary


def test_missing_config_is_unknown_not_an_error(tmp_path):
    d = _model_with_config(tmp_path, name="noconfig", commits={"c1": None})
    labels, primary = detect_quants([fe("model.safetensors")], d)
    assert (labels, primary) == (["unknown"], "unknown")


def test_invalid_json_is_tolerated(tmp_path):
    d = _model_with_config(tmp_path, name="brokenjson", commits={"c1": "{not json!!"})
    labels, primary = detect_quants([fe("model.safetensors")], d)
    assert (labels, primary) == (["unknown"], "unknown")


def test_oversized_config_is_skipped(tmp_path):
    payload = json.dumps({"quantization_config": {"quant_method": "gptq", "bits": 4}})
    padded = payload + " " * (300 * 1024)  # > 256 KiB limit → never parsed
    d = _model_with_config(tmp_path, name="huge", commits={"c1": padded})
    labels, primary = detect_quants([fe("model.safetensors")], d)
    assert (labels, primary) == (["unknown"], "unknown")


def test_first_sorted_commit_wins_on_conflict(tmp_path):
    d = _model_with_config(
        tmp_path, name="multicommit",
        commits={"zzz": json.dumps({"torch_dtype": "bfloat16"}),
                 "aaa": json.dumps({"torch_dtype": "float16"})},
    )
    labels, _ = detect_quants([fe("model.safetensors")], d)
    assert labels == ["FP16"]  # alphabetically first commit directory


# --------------------------------------------------------------------------- #
# req. 7 — ordering, dedupe, no-weights and primary rules
# --------------------------------------------------------------------------- #
def test_no_weights_returns_empty_and_unknown(tmp_path):
    d = _model_with_config(tmp_path, commits={"c1": json.dumps({"torch_dtype": "float32"})})
    assert detect_quants([fe("config.json"), fe("README.md")], d) == ([], "unknown")
    assert detect_quants([], tmp_path) == ([], "unknown")


def test_labels_canonical_order_then_transformers_and_dedup(tmp_path):
    files = [fe("b-Q8_0.gguf", size=10), fe("a-F16.gguf", size=5), fe("c-Q8_0-copy.gguf", size=5)]
    labels, primary = detect_quants(files, tmp_path)
    # Q8_0 precedes F16 in the canonical table; duplicates collapse
    assert labels == ["Q8_0", "F16"]
    assert primary == "Q8_0"  # largest weight file (size 10) carries Q8_0


def test_gguf_tokens_then_config_dtype(tmp_path):
    d = _model_with_config(tmp_path, commits={"c1": json.dumps({"torch_dtype": "float16"})})
    labels, primary = detect_quants([fe("m-Q4_K_M.gguf", size=7)], d)
    assert labels == ["Q4_K_M", "FP16"]  # GGUF canonical first, transformers last
    assert primary == "Q4_K_M"


def test_primary_ties_break_alphabetically(tmp_path):
    files = [fe("z-Q8_0.gguf", size=50), fe("y-F16.gguf", size=50)]
    _, primary = detect_quants(files, tmp_path)
    assert primary == "F16"  # equal sizes → alphabetical label wins


def test_detect_quants_does_not_mutate_input_entries(tmp_path):
    original = fe("m-Q8_0.gguf", size=3)
    detect_quants([original], tmp_path)
    assert original.quant is None and original.is_weight is False  # frozen copies only (ADL-20)
