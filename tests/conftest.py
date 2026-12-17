"""Shared pytest fixtures and synthetic Hugging Face cache builders (SP-00).

Everything here is TINY (a few hundred bytes per blob) and lives under pytest's
``tmp_path``. The live cache (../.cache/huggingface/hub) is only ever read.
"""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path

import pytest

# Must be set before any Qt import in the test process (no display here).
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

WORKSPACE_ROOT = Path(__file__).resolve().parents[2]
REAL_CACHE_DEFAULT = WORKSPACE_ROOT / ".cache" / "huggingface" / "hub"


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def sha256_of(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha1_of(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


def make_blob(directory: Path, data: bytes, name: str | None = None) -> Path:
    """Write ``data`` into ``directory/<name>`` (default: sha1 of data)."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / (name or sha1_of(data))
    path.write_bytes(data)
    return path


def make_link(target: Path, link_path: Path) -> Path:
    """Create a *relative* symlink at ``link_path`` pointing to ``target``."""
    link_path.parent.mkdir(parents=True, exist_ok=True)
    rel = os.path.relpath(target, start=link_path.parent)
    os.symlink(rel, link_path)
    return link_path


def link_hops(path: Path, limit: int = 40) -> int:
    """Count symlinks traversed from ``path`` to its final target (test helper)."""
    hops = 0
    current = path
    seen: set[str] = set()
    while current.is_symlink():
        key = str(current)
        if key in seen or hops >= limit:
            return -1
        seen.add(key)
        target = os.readlink(current)
        current = (current.parent / target) if not os.path.isabs(target) else Path(target)
        hops += 1
    return hops


@dataclass
class BuiltModel:
    """A synthetic ``models--org--name`` directory."""

    path: Path
    org: str
    name: str
    commit: str
    layout: str = "classic"
    blobs: dict[str, str] = field(default_factory=dict)  # rel_path -> blob id

    @property
    def repo_id(self) -> str:
        return f"{self.org}/{self.name}"

    @property
    def dirname(self) -> str:
        return f"models--{self.org}--{self.name}"

    @property
    def snapshot_dir(self) -> Path:
        return self.path / "snapshots" / self.commit

    def __fspath__(self) -> str:  # usable where a Path is expected
        return str(self.path)


@dataclass
class CacheTree:
    root: Path
    models: list[BuiltModel]

    def model(self, repo_id: str) -> BuiltModel:
        for m in self.models:
            if m.repo_id == repo_id:
                return m
        raise KeyError(repo_id)


# --------------------------------------------------------------------------- #
# builders
# --------------------------------------------------------------------------- #
def build_model(
    cache_root: Path,
    org: str,
    name: str,
    files: dict[str, bytes],
    *,
    layout: str = "classic",
    commit: str | None = None,
    ref: str = "main",
) -> BuiltModel:
    """Build one ``models--<org>--<name>`` directory inside ``cache_root``.

    layout="classic": real sha1-named blobs in the model's own blobs/ dir,
                       snapshot entries are 1-hop relative symlinks.
    layout="shared":  sha256-named blobs live in ``cache_root/blobs/<xx>/<sha>``
                       (huggingface_hub 1.x shared store); the model's blobs/<sha>
                       entry is a symlink ../../blobs/<xx>/<sha> (so snapshot
                       entries become 2-hop cascades), and a ``<sha>.refs`` sidecar
                       lists the referrer.
    """
    model_dir = cache_root / f"models--{org}--{name}"
    model_dir.mkdir(parents=True, exist_ok=True)
    commit = commit or sha1_of(f"commit:{org}/{name}".encode())
    snapshot_dir = model_dir / "snapshots" / commit
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    (model_dir / "refs").mkdir(exist_ok=True)
    (model_dir / "refs" / ref).write_text(commit + "\n")
    (model_dir / "blobs").mkdir(exist_ok=True)

    blobs: dict[str, str] = {}
    for rel_path, data in files.items():
        if layout == "shared":
            blob_id = sha256_of(data)
            hub_dir = cache_root / "blobs" / blob_id[:2]
            hub_dir.mkdir(parents=True, exist_ok=True)
            marker = cache_root / "blobs" / ".huggingface-shared-blobs"
            if not marker.exists():
                marker.write_text("1\n")
            hub_blob = hub_dir / blob_id
            if not hub_blob.exists():
                hub_blob.write_bytes(data)
            model_blob = model_dir / "blobs" / blob_id
            if not model_blob.exists() and not model_blob.is_symlink():
                os.symlink(os.path.relpath(hub_blob, model_dir / "blobs"), model_blob)
            refs_sidecar = hub_dir / f"{blob_id}.refs"
            referrer = f"{model_dir.name}/blobs/{blob_id}"
            existing = refs_sidecar.read_text().splitlines() if refs_sidecar.exists() else []
            if referrer not in existing:
                with refs_sidecar.open("a") as fh:
                    fh.write(referrer + "\n")
        else:
            blob_id = sha1_of(data)
            model_blob = model_dir / "blobs" / blob_id
            if not model_blob.exists():
                model_blob.write_bytes(data)
        blobs[rel_path] = blob_id

        snap_file = snapshot_dir / rel_path
        snap_file.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(os.path.relpath(model_blob, snap_file.parent), snap_file)

    return BuiltModel(model_dir, org, name, commit, layout, blobs)


def add_lock(cache_root: Path, model: BuiltModel, name: str = "studio-main.lock") -> Path:
    locks = cache_root / ".locks" / model.dirname
    locks.mkdir(parents=True, exist_ok=True)
    lock = locks / name
    lock.write_text("")
    return lock


def add_tree_manifest(model: BuiltModel) -> Path:
    trees = model.path / "trees"
    trees.mkdir(exist_ok=True)
    manifest = {
        "format_version": 1,
        "files": {
            rel: {"size": (model.snapshot_dir / rel).stat().st_size, "blob_id": blob}
            for rel, blob in model.blobs.items()
        },
    }
    path = trees / f"{model.commit}.json"
    path.write_text(json.dumps(manifest, indent=1))
    return path


# --------------------------------------------------------------------------- #
# fixtures
# --------------------------------------------------------------------------- #
@pytest.fixture
def classic_cache(tmp_path: Path) -> CacheTree:
    """Classic layout: real sha1 blobs inside each model dir, 1-hop snapshot links."""
    root = tmp_path / "classic" / "hub"
    root.mkdir(parents=True)
    (root / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55\n")
    m1 = build_model(
        root, "acme", "tiny-bert",
        {
            "config.json": b'{"torch_dtype": "float16", "model_type": "bert"}',
            "model.safetensors": b"safetensors-payload-0001" * 8,
            "tokenizer.json": b'{"version": "1.0"}',
        },
    )
    m2 = build_model(
        root, "acme", "tiny-gpt",
        {
            "config.json": b'{"torch_dtype": "bfloat16", "model_type": "gpt2"}',
            "model.safetensors": b"gpt-payload" * 32,
        },
    )
    return CacheTree(root, [m1, m2])


@pytest.fixture
def shared_blob_cache(tmp_path: Path) -> CacheTree:
    """huggingface_hub 1.x shared-blob layout (mirrors the live 121 GB cache)."""
    root = tmp_path / "shared" / "hub"
    root.mkdir(parents=True)
    (root / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55\n")
    shared_bytes = b"SHARED-WEIGHT-BLOCK-" * 64  # one blob referenced by two models

    qwen = build_model(
        root, "unsloth", "Qwen4-35B-A3B-GGUF",
        {
            "Q8_0/Qwen4-35B-A3B-Q8_0-00001-of-00002.gguf": shared_bytes,
            "Q8_0/Qwen4-35B-A3B-Q8_0-00002-of-00002.gguf": b"second-shard" * 16,
            "mmproj-F16.gguf": b"mmproj-f16" * 8,
            "MTP/dflash-Qwen4-35B-A3B-Q8_0.gguf": b"dflash" * 4,
        },
        layout="shared",
    )
    nokeep = build_model(
        root, "nokeepai", "Qwen4-35B-A3B-Unbound-GGUF",
        {
            "Q8_0/Qwen4-35B-A3B-Unbound-Q8_0-00001-of-00002.gguf": shared_bytes,
            "mmproj-BF16.gguf": b"mmproj-bf16" * 8,
        },
        layout="shared",
    )
    bge = build_model(
        root, "unsloth", "bge-small-en-v1.5",
        {
            "config.json": b'{"torch_dtype": "float32", "model_type": "bert"}',
            "model.safetensors": b"bge-weights" * 12,
        },
        layout="classic",
    )
    add_tree_manifest(qwen)
    (qwen.path / ".transport.companion").write_text("1\n")
    add_lock(root, qwen)
    add_lock(root, qwen, f"{qwen.blobs['Q8_0/Qwen4-35B-A3B-Q8_0-00001-of-00002.gguf']}.lock")
    add_lock(root, nokeep)
    return CacheTree(root, [qwen, nokeep, bge])


@pytest.fixture
def gguf_cache(tmp_path: Path) -> CacheTree:
    """GGUF repo with sharded quant dirs, mmproj and an MTP subdirectory."""
    root = tmp_path / "gguf" / "hub"
    root.mkdir(parents=True)
    m = build_model(
        root, "unsloth", "Qwen4-35B-A3B-GGUF",
        {
            "Q8_0/Qwen4-35B-A3B-Q8_0-00001-of-00002.gguf": b"q8-shard-1" * 10,
            "Q8_0/Qwen4-35B-A3B-Q8_0-00002-of-00002.gguf": b"q8-shard-2" * 10,
            "mmproj-BF16.gguf": b"mmproj-bf16" * 5,
            "MTP/dflash-Qwen4-35B-A3B-Q8_0.gguf": b"dflash" * 3,
            "README.md": b"# Qwen4\n",
        },
        layout="shared",
    )
    return CacheTree(root, [m])


@pytest.fixture
def partial_cache(tmp_path: Path) -> CacheTree:
    """A model with an .incomplete blob and an active download lock."""
    root = tmp_path / "partial" / "hub"
    root.mkdir(parents=True)
    m = build_model(
        root, "acme", "half-downloaded",
        {
            "config.json": b'{"torch_dtype": "float16"}',
            "model.safetensors": b"complete-weights" * 8,
        },
    )
    inc_sha = sha256_of(b"never-finished")
    (m.path / "blobs" / f"{inc_sha}.incomplete").write_bytes(b"partial")
    add_lock(root, m, f"{inc_sha}.lock")
    return CacheTree(root, [m])


@pytest.fixture
def broken_cache(tmp_path: Path) -> CacheTree:
    """A model whose snapshot contains a dangling symlink."""
    root = tmp_path / "broken" / "hub"
    root.mkdir(parents=True)
    m = build_model(
        root, "acme", "broken-links",
        {"config.json": b'{"torch_dtype": "float16"}', "model.safetensors": b"w" * 16},
    )
    os.symlink("../../blobs/" + "0" * 40, m.snapshot_dir / "missing.safetensors")
    return CacheTree(root, [m])


@pytest.fixture
def loop_cache(tmp_path: Path) -> CacheTree:
    """A model whose snapshot contains a symlink loop (a -> b -> a)."""
    root = tmp_path / "loop" / "hub"
    root.mkdir(parents=True)
    m = build_model(root, "acme", "looping", {"config.json": b'{"torch_dtype": "float16"}'})
    os.symlink("b", m.snapshot_dir / "a")
    os.symlink("a", m.snapshot_dir / "b")
    return CacheTree(root, [m])


@pytest.fixture
def external_model_cache(tmp_path: Path) -> CacheTree:
    """A model dir that is a symlink to a directory outside the cache root
    (the state produced by Move & Symlink)."""
    root = tmp_path / "external" / "hub"
    root.mkdir(parents=True)
    built = build_model(tmp_path / "external" / "cold", "acme", "moved-model",
                        {"config.json": b'{"torch_dtype": "float16"}',
                         "model.safetensors": b"cold-weights" * 8})
    link = root / "models--acme--moved-model"
    os.symlink(built.path, link)
    return CacheTree(root, [BuiltModel(link, "acme", "moved-model", built.commit,
                                       "classic", dict(built.blobs))])


@pytest.fixture
def real_cache() -> Path:
    """The live cache on this machine — READ-ONLY reference, skipped if absent."""
    path = Path(os.environ.get("HF_ANALYST_REAL_CACHE", REAL_CACHE_DEFAULT))
    if not path.is_dir():
        pytest.skip(f"live cache not present: {path}")
    return path


# --------------------------------------------------------------------------- #
# SP-12 folder-layout fixtures
# --------------------------------------------------------------------------- #
@pytest.fixture
def lmstudio_models(tmp_path: Path) -> Path:
    """LM Studio-style folder: <publisher>/<model>/*.gguf + model.yaml + config.json.

    Contains a complete publisher/model model, a ``*.incomplete`` partial model,
    a no-weights directory (not a model) and a hidden directory (skipped).
    """
    root = tmp_path / "lmstudio" / "models"
    complete = root / "lmstudio-community" / "Qwen3-8B-GGUF"
    complete.mkdir(parents=True)
    (complete / "Qwen3-8B-Q4_K_M.gguf").write_bytes(b"q4km" * 32)   # 128 B
    (complete / "mmproj-F16.gguf").write_bytes(b"mm" * 8)            # 16 B
    (complete / "model.yaml").write_text("quantization: Q4_K_M\n", encoding="utf-8")
    (complete / "config.json").write_text('{"torch_dtype": "bfloat16"}', encoding="utf-8")
    partial = root / "lmstudio-community" / "Half-GGUF"
    partial.mkdir(parents=True)
    (partial / "Half-Q4_K_S.gguf").write_bytes(b"h" * 40)
    (partial / "Half-Q4_K_S.gguf.incomplete").write_bytes(b"partial")
    docs_only = root / "lmstudio-community" / "docs-only"
    docs_only.mkdir(parents=True)
    (docs_only / "README.md").write_text("no weights here", encoding="utf-8")
    hidden = root / ".internal"
    hidden.mkdir(parents=True)
    (hidden / "x.gguf").write_bytes(b"hidden")
    return root


@pytest.fixture
def unsloth_models(tmp_path: Path) -> Path:
    """Unsloth-style folder with flat <model>, <org>/<name> and an MLX 4bit model."""
    root = tmp_path / "unsloth" / "models"
    flat = root / "Llama-3.2-1B-Instruct"
    flat.mkdir(parents=True)
    (flat / "model.safetensors").write_bytes(b"s" * 200)
    (flat / "config.json").write_text('{"torch_dtype": "bfloat16"}', encoding="utf-8")
    org = root / "unsloth" / "Llama-3.2-3B-Instruct"
    org.mkdir(parents=True)
    (org / "model.safetensors").write_bytes(b"t" * 300)
    (org / "config.json").write_text('{"torch_dtype": "bfloat16"}', encoding="utf-8")
    mlx = root / "mlx-community" / "Llama-3.2-1B-4bit"
    mlx.mkdir(parents=True)
    (mlx / "weights.safetensors").write_bytes(b"m" * 120)
    (mlx / "config.json").write_text(
        '{"quantization_config": {"quant_method": "mlx", "bits": 4}, '
        '"torch_dtype": "bfloat16"}',
        encoding="utf-8",
    )
    return root


@pytest.fixture
def external_hf_cache(tmp_path: Path) -> CacheTree:
    """An external HF-hub-layout cache (shared-blob layout, one model)."""
    root = tmp_path / "external_hf" / "hub"
    root.mkdir(parents=True)
    m = build_model(
        root, "acme", "external-model",
        {
            "config.json": b'{"torch_dtype": "float16"}',
            "model.safetensors": b"external-weights" * 12,
        },
        layout="shared",
    )
    return CacheTree(root, [m])


@pytest.fixture
def generic_models(tmp_path: Path) -> Path:
    """Generic folder: flat model + publisher/model sharing one symlinked weight."""
    root = tmp_path / "generic_models"
    shared = tmp_path / "shared_weights.bin"
    shared.write_bytes(b"SHARED-WEIGHT" * 25)   # 325 B
    flat = root / "flat-model"
    flat.mkdir(parents=True)
    (flat / "weights.gguf").write_bytes(b"f" * 100)
    os.symlink(shared, flat / "shared.bin")
    pub = root / "acme" / "shared-model"
    pub.mkdir(parents=True)
    (pub / "model-Q8_0.gguf").write_bytes(b"p" * 80)
    os.symlink(shared, pub / "shared.bin")
    return root


# --------------------------------------------------------------------------- #
# SP-15 — multi-root synthetic home (discovery → scan → tree → operations)
# --------------------------------------------------------------------------- #
@dataclass
class MultiRootHome:
    """A synthetic home exercising every cache-tree kind + edge-case roots."""

    home: Path
    env: dict[str, str]
    config: object                       # hf_analyst.config.Config
    hf_root: Path                        # primary HF cache (shared-blob layout)
    unsloth_root: Path                   # ~/.unsloth/studio/models
    lmstudio_root: Path                  # ~/.lmstudio/models
    external_hf_root: Path               # user extra root (hf_cache_external)
    generic_root: Path                   # user extra root (models_folder)
    missing_root: Path                   # user extra root that does not exist
    nested_root: Path                    # user extra root nested in generic_root
    hf_tree: CacheTree                   # 2 shared-blob models + 1 partial
    external_tree: CacheTree
    lm_complete: Path
    lm_partial: Path
    org_model: Path                      # unsloth org/model
    flat_model: Path                     # unsloth flat model
    g_flat: Path                         # generic flat model
    g_pub: Path                          # generic publisher model


def build_multi_root_home(base: Path) -> MultiRootHome:
    """Build the SP-15 multi-root fixture under ``base`` (tiny files only).

    Layout (SP-15 req. 8):

    * primary HF cache (``<home>/.cache/huggingface/hub``): two shared-blob
      models sharing one blob (``acme/shared-alpha``, ``acme/shared-beta``) and
      one PARTIAL model (``acme/partial-model`` with an ``.incomplete`` blob +
      lock) for the redownload path;
    * external HF cache (``<base>/external_drive/hub``): 1 model, user root;
    * Unsloth models folder (``<home>/.unsloth/studio/models``): ``org/model``
      with config.json + gguf and a flat model;
    * LM Studio folder (``<home>/.lmstudio/models``): a complete
      ``publisher/model`` (gguf + model.yaml + config.json) and a partial one
      (``*.incomplete``);
    * generic models folder (``<base>/generic_models``): flat + publisher model;
    * a missing user root, a duplicate user root (same path as the external HF
      cache) and a nested user root (inside the generic folder).
    """
    from hf_analyst.config import Config

    base = Path(base)
    home = base / "home"
    home.mkdir(parents=True, exist_ok=True)

    # -- primary HF cache: shared-blob layout --------------------------------- #
    hf_root = home / ".cache" / "huggingface" / "hub"
    hf_root.mkdir(parents=True)
    (hf_root / "CACHEDIR.TAG").write_text(
        "Signature: 8a477f597d28d172789f06886806bc55\n"
    )
    shared_bytes = b"MULTI-ROOT-SHARED-BLOB-" * 40
    alpha = build_model(
        hf_root, "acme", "shared-alpha",
        {
            "config.json": b'{"torch_dtype": "float16"}',
            "model.safetensors": shared_bytes,
            "tokenizer.json": b'{"version": "1.0"}',
        },
        layout="shared",
    )
    beta = build_model(
        hf_root, "acme", "shared-beta",
        {
            "config.json": b'{"torch_dtype": "float16"}',
            "model.safetensors": shared_bytes,
        },
        layout="shared",
    )
    partial = build_model(
        hf_root, "acme", "partial-model",
        {
            "config.json": b'{"torch_dtype": "float16"}',
            "model.safetensors": b"partial-complete-weights" * 4,
        },
    )
    inc_sha = sha256_of(b"never-finished-download")
    (partial.path / "blobs" / f"{inc_sha}.incomplete").write_bytes(b"partial")
    lock_dir = hf_root / ".locks" / partial.dirname
    lock_dir.mkdir(parents=True, exist_ok=True)
    (lock_dir / f"{inc_sha}.lock").write_text("")
    hf_tree = CacheTree(hf_root, [alpha, beta, partial])

    # -- external HF cache (user root) ---------------------------------------- #
    external_hf_root = base / "external_drive" / "hub"
    external_hf_root.mkdir(parents=True)
    ext_model = build_model(
        external_hf_root, "acme", "external-model",
        {
            "config.json": b'{"torch_dtype": "float16"}',
            "model.safetensors": b"external-weights" * 12,
        },
        layout="shared",
    )
    external_tree = CacheTree(external_hf_root, [ext_model])

    # -- Unsloth Studio models folder (auto-detected) ------------------------- #
    unsloth_root = home / ".unsloth" / "studio" / "models"
    org_model = unsloth_root / "unsloth" / "Llama-3.2-3B-Instruct"
    org_model.mkdir(parents=True)
    (org_model / "Llama-3.2-3B-Q4_K_M.gguf").write_bytes(b"u" * 240)
    (org_model / "config.json").write_text(
        '{"torch_dtype": "bfloat16"}', encoding="utf-8"
    )
    flat_model = unsloth_root / "Llama-3.2-1B-Instruct"
    flat_model.mkdir(parents=True)
    (flat_model / "model.safetensors").write_bytes(b"s" * 160)
    (flat_model / "config.json").write_text(
        '{"torch_dtype": "bfloat16"}', encoding="utf-8"
    )

    # -- LM Studio models folder (auto-detected) ------------------------------ #
    lmstudio_root = home / ".lmstudio" / "models"
    lm_complete = lmstudio_root / "lmstudio-community" / "Qwen3-8B-GGUF"
    lm_complete.mkdir(parents=True)
    (lm_complete / "Qwen3-8B-Q4_K_M.gguf").write_bytes(b"q" * 128)
    (lm_complete / "model.yaml").write_text("quantization: Q4_K_M\n", encoding="utf-8")
    (lm_complete / "config.json").write_text(
        '{"torch_dtype": "bfloat16"}', encoding="utf-8"
    )
    lm_partial = lmstudio_root / "lmstudio-community" / "Half-GGUF"
    lm_partial.mkdir(parents=True)
    (lm_partial / "Half-Q4_K_S.gguf").write_bytes(b"h" * 40)
    (lm_partial / "Half-Q4_K_S.gguf.incomplete").write_bytes(b"partial")

    # -- generic models folder (user root): flat + publisher ------------------ #
    generic_root = base / "generic_models"
    g_flat = generic_root / "flat-model"
    g_flat.mkdir(parents=True)
    (g_flat / "weights-Q8_0.gguf").write_bytes(b"f" * 100)
    g_pub = generic_root / "acme" / "pub-model"
    g_pub.mkdir(parents=True)
    (g_pub / "model-Q8_0.gguf").write_bytes(b"p" * 80)

    # -- edge-case user roots: missing, duplicate path, nested --------------- #
    missing_root = base / "missing_models"
    nested_root = generic_root / "acme"

    config = Config()
    config.extra_roots = [
        {"kind": "hf_cache_external", "path": str(external_hf_root)},
        {"kind": "models_folder", "path": str(generic_root)},
        {"kind": "models_folder", "path": str(missing_root)},
        {"kind": "models_folder", "path": str(external_hf_root)},  # duplicate path
        {"kind": "models_folder", "path": str(nested_root)},       # nested root
    ]
    env = {"HOME": str(home)}
    return MultiRootHome(
        home=home, env=env, config=config,
        hf_root=hf_root, unsloth_root=unsloth_root, lmstudio_root=lmstudio_root,
        external_hf_root=external_hf_root, generic_root=generic_root,
        missing_root=missing_root, nested_root=nested_root,
        hf_tree=hf_tree, external_tree=external_tree,
        lm_complete=lm_complete, lm_partial=lm_partial,
        org_model=org_model, flat_model=flat_model,
        g_flat=g_flat, g_pub=g_pub,
    )


@pytest.fixture
def multi_root_home(tmp_path: Path) -> MultiRootHome:
    """SP-15 synthetic home with all five cache-tree kinds + edge-case roots."""
    return build_multi_root_home(tmp_path / "multi")
