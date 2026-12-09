"""Tests for pinned ACP registry parsing, bounded offline cache, lock records, and drift."""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest import mock

from code_mower import acp
from code_mower.acp.registry import ACP_LOCK_RECORD_SCHEMA, AcpError, AcpLockRecord, AcpRegistryError, detect_lock_drift, load_cached_registry, materialize_lock_record, parse_registry_index, save_cached_registry

DIGEST_A, DIGEST_B = "a" * 64, "b" * 64


def _entry(**overrides: object) -> dict[str, object]:
    return {
        "agent_id": "demo-acp", "display_name": "Demo ACP Agent", "version": "1.2.3",
        "adapter_version": "0.4.1", "transport": "acp_stdio", "distribution_kind": "uvx",
        "platforms": {
            "darwin-arm64": {"argv": ["uvx", "demo-acp==1.2.3", "--acp"]},
            "linux-x86_64": {"argv": ["/usr/bin/env", "uvx", "--from", "demo-acp==1.2.3", "demo-acp", "--acp"], "sha256": DIGEST_B},
        },
        "runtime_requirements": ["python>=3.12"], "auth_methods": ["oauth_browser", "api_key_env"], "sha256": DIGEST_A, **overrides,
    }


def _index_bytes(*entries: dict[str, object], schema_version: object = 1) -> bytes:
    return json.dumps({"schema_version": schema_version, "entries": list(entries or (_entry(),))}).encode("utf-8")


class AcpRegistryTests(unittest.TestCase):
    def test_valid_parse_pinned_missing_digest_and_exports(self) -> None:
        self.assertIs(acp.parse_registry_index, parse_registry_index)
        self.assertTrue(issubclass(AcpRegistryError, (AcpError, ValueError)))
        idx = parse_registry_index(_index_bytes(_entry(), _entry(agent_id="no-digest", sha256=None), _entry(agent_id="npx-agent", distribution_kind="npx", platforms={"darwin-arm64": {"argv": ["npx", "-y", "@scope/foo@1.2.3", "--acp"]}, "linux-x86_64": {"argv": ["npx", "--package=@scope/foo@1.2.3", "foo-bin"]}, "win32-x86_64": {"argv": ["npx", "-pdemo-acp@1.2.3", "demo-acp"]}}), _entry(agent_id="npx-bundled", distribution_kind="npx", platforms={"darwin-arm64": {"argv": ["npx", "-ypdemo-acp@1.2.3", "agent-cli"]}, "linux-x86_64": {"argv": ["npx", "-p", "demo-acp@1.2.3", "demo-acp"]}}), _entry(agent_id="uvx-pep440", distribution_kind="uvx", version="1.2.3+cpu", platforms={"darwin-arm64": {"argv": ["uvx", "--python", "3.12", "--with", "helper==1.0.0", "demo-acp==1.2.3+cpu", "--acp"]}}), _entry(agent_id="pip-epoch", distribution_kind="pip", version="1!2.0.0", platforms={"darwin-arm64": {"argv": ["python3", "-m", "pip", "install", "--no-deps", "demo-acp==1!2.0.0"]}}), _entry(agent_id="bin-agent", distribution_kind="binary", platforms={"darwin-arm64": {"argv": ["/usr/local/bin/demo-acp", "--stdio"]}, "linux-x86_64": {"argv": ["/usr/bin/env", "node", "demo.js", "--acp"]}}), schema_version="code_mower.acpRegistryIndex.v1"))
        e1, e2 = idx.get_entry("demo-acp"), idx.get_entry("no-digest")
        assert e1 is not None and e2 is not None
        self.assertEqual((e1.integrity_status, e1.qualification_state, e2.integrity_status, e2.sha256), ("pinned_digest", "untested", "unverified_missing_digest", None))
        with self.assertRaises(TypeError):
            e1.platforms["extra"] = e1.platforms["darwin-arm64"]  # type: ignore[index]
        self.assertEqual((len(idx.raw_sha256), idx.to_dict()["entries"][0]["agent_id"]), (64, "demo-acp"))

    def test_byte_cap_before_json_loads_and_bad_max_bytes(self) -> None:
        payload = _index_bytes()
        with mock.patch("code_mower.acp.registry.json.loads", side_effect=AssertionError("must not parse")):
            with self.assertRaises(AcpRegistryError):
                parse_registry_index(payload, max_bytes=len(payload) - 1)
        for bad_cap in (True, False, 0, -5, 1.5, "100"):
            with self.subTest(bad_cap=bad_cap), self.assertRaises(AcpRegistryError):
                parse_registry_index(payload, max_bytes=bad_cap)  # type: ignore[arg-type]

    def test_strict_parser_rejections_and_secret_redaction(self) -> None:
        bad: list[tuple[str, object]] = [
            ("non_bytes", "{}"), ("empty", b""), ("bad_utf8", b"\xff\xfe"), ("bad_json", b"{bad"), ("non_map", b"[]"),
            ("dup_key", b'{"schema_version":1,"schema_version":1,"entries":[]}'), ("nan", b'{"schema_version":NaN,"entries":[]}'),
            ("bool_sv", _index_bytes(schema_version=True)), ("float_sv", _index_bytes(schema_version=1.0)), ("list_sv", _index_bytes(schema_version=[])), ("dict_sv", _index_bytes(schema_version={})), ("sv2", _index_bytes(schema_version=2)), ("dup_id", _index_bytes(_entry(), _entry())),
            ("dist", _index_bytes(_entry(distribution_kind="curl_pipe"))), ("transport", _index_bytes(_entry(transport="http"))),
            ("empty_sha", _index_bytes(_entry(sha256=""))), ("upper_sha", _index_bytes(_entry(sha256="A" * 64))), ("short_sha", _index_bytes(_entry(sha256="abc123"))),
            ("qual", _index_bytes(_entry(qualification_state="promoted_reviewer"))), ("auth_key", _index_bytes(_entry(authority_granted=True))),
            ("shell_key", _index_bytes(_entry(platforms={"darwin-arm64": {"argv": ["demo"], "shell": True}}))),
        ]
        for tag in ("latest", "Latest", "canary", "nightly", "next", "head", "main", "master", "1.x", "1.2.x", "1.2.X", "1.2.*", "1.2.3.x", "v2.0.X", "1.0-latest", "^1.2.3", "~1.2.3", ">=1.2.0", " ", ""):
            bad.extend([(f"v:{tag}", _index_bytes(_entry(version=tag))), (f"a:{tag}", _index_bytes(_entry(adapter_version=tag)))])
        for argv in ("demo --acp", [], [""], ["demo", "a\x00b"], ["demo", "a\nb"], ["demo --acp"], ["demo;id"], ["sh", "-c", "x"], ["/bin/bash", "-lc", "x"], ["bash.exe", "-c", "x"], ["sh.exe", "-c", "x"], ["cmd.exe", "/c", "x"], ["pwsh", "-c", "x"], ["/usr/bin/env", "sh", "-c", "x"], ["/usr/bin/env", "bash.exe", "-c", "x"], ["/usr/bin/env", "-u", "HOME", "bash", "-c", "x"], ["/usr/bin/env", "-P", "/bin", "sh", "-c", "x"], ["/usr/bin/env", "-S", "sh -c x"], ["/usr/bin/env", "env", "zsh", "-c", "x"], ["/usr/bin/env"]):
            bad.append((f"argv:{argv!r}", _index_bytes(_entry(distribution_kind="binary", platforms={"darwin-arm64": {"argv": argv}}))))
        for kind, argv in (
            ("uvx", ["uvx", "demo-acp"]), ("uvx", ["uvx", "demo-acp==2.0.0"]), ("uvx", ["uvx", "--from", "demo-acp", "demo-acp"]),
            ("uvx", ["uvx", "--from", "demo-acp==1.2.3"]), ("uvx", ["uvx", "-w", "unpinned", "demo-acp==1.2.3"]), ("uvx", ["uvx", "--with", "helper@1.0.0", "demo-acp==1.2.3"]), ("uvx", ["node", "demo.js"]),
            ("uvx", ["uvx", "--extra-index-url", "https://evil.test", "demo-acp==1.2.3"]), ("uvx", ["uvx", "--python", "--offline", "demo-acp==1.2.3"]),
            ("npx", ["npx", "@scope/foo"]), ("npx", ["npx", "-y", "@scope/foo@2.0.0"]), ("npx", ["npx", "-y", "@scope/foo@latest"]),
            ("npx", ["npx", "-p", "demo-acp@1.2.3"]), ("npx", ["npx", "-p", "unpinned-evil", "demo-acp@1.2.3"]), ("npx", ["npx", "-yc", "demo-acp@1.2.3"]),
            ("npx", ["npx", "--unknown-flag", "demo-acp@1.2.3"]), ("npx", ["npx", "--registry", "https://evil.test", "demo-acp@1.2.3"]),
            ("npx", ["npx", "-p", "@scope/foo@1.2.3", "-c", "id"]), ("npx", ["npx", "-p", "@scope/foo@2.0.0", "foo"]),
            ("pip", ["pip", "install", "demo-acp"]), ("pip", ["pip", "install", "demo-acp==2.0.0"]), ("pip", ["pip", "install", "demo-acp>=1.2.3"]),
            ("pip", ["pip", "install", "demo-acp==1.2.3", "unpinned"]), ("pip", ["pip", "install", "-r", "reqs.txt"]), ("pip", ["pip", "install", "--pre", "demo-acp==1.2.3"]), ("pip", ["pip", "install", "--require-hashes", "demo-acp==1.2.3"]),
            ("binary", ["npx", "unpinned-pkg"]), ("binary", ["uvx", "unpinned-pkg"]), ("binary", ["pip", "install", "unpinned-pkg"]), ("binary", ["/usr/bin/env", "npx", "unpinned-pkg"]), ("binary", ["python3", "-m", "pip", "install", "unpinned-pkg"]), ("binary", ["python3", "-I", "-m", "uv", "tool", "run", "unpinned-pkg"]),
        ):
            bad.append((f"pin:{kind}:{argv!r}", _index_bytes(_entry(distribution_kind=kind, platforms={"darwin-arm64": {"argv": argv}}))))
        for kind, ver, argv in (
            ("npx", "1.2", ["npx", "@scope/foo@1.2"]), ("npx", "v1.2.3", ["npx", "@scope/foo@v1.2.3"]), ("npx", "1!2.0.0", ["npx", "@scope/foo@1!2.0.0"]),
            ("uvx", "1.2.3-rc.1", ["uvx", "demo-acp==1.2.3-rc.1"]), ("pip", "v1.2.3", ["pip", "install", "demo-acp==v1.2.3"]),
        ):
            bad.append((f"semver:{kind}:{ver}", _index_bytes(_entry(distribution_kind=kind, version=ver, platforms={"darwin-arm64": {"argv": argv}}))))
        for name, raw in bad:
            with self.subTest(name=name), self.assertRaises(AcpRegistryError):
                parse_registry_index(raw)  # type: ignore[arg-type]
        for surrogate_payload in (
            _index_bytes(_entry()).replace(b'"Demo ACP Agent"', rb'"Demo \ud800 Agent"'),
            _index_bytes(_entry(distribution_kind="binary", platforms={"darwin-arm64": {"argv": ["demo", "ARG"]}})).replace(b'"ARG"', rb'"\ud800"'),
        ):
            with self.assertRaises(AcpRegistryError):
                parse_registry_index(surrogate_payload)
        fake_secret = "ghp_" + "A" * 36
        with self.assertRaises(AcpRegistryError) as ctx:
            parse_registry_index(_index_bytes(_entry(display_name=fake_secret)))
        self.assertNotIn(fake_secret, str(ctx.exception))

    def test_offline_cache_roundtrip_corrupt_oversized_and_containment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, cache = Path(tmp), Path(tmp) / "nested" / "registry.json"
            self.assertEqual(load_cached_registry(cache, trusted_root=root).status, "unavailable_offline")
            raw_extra = json.dumps({"schema_version": 1, "extra_top": "ghp_" + "B" * 36, "entries": [{**_entry(), "extra_unrecognized": "ghp_" + "C" * 36}]}).encode("utf-8")
            saved = save_cached_registry(cache, bytearray(raw_extra), trusted_root=root)
            written_text = saved.read_text(encoding="utf-8")
            self.assertNotIn("extra_unrecognized", written_text)
            self.assertNotIn("extra_top", written_text)
            self.assertNotIn("ghp_", written_text)
            loaded = load_cached_registry(cache, trusted_root=root)
            self.assertTrue(loaded.status == "loaded" and loaded.index is not None and loaded.index.get_entry("demo-acp") is not None)
            self.assertEqual(load_cached_registry(cache, trusted_root=root, max_bytes=16).status, "corrupt_cache")
            for bad_sv in ([], {}, 1.0, True):
                cache.write_bytes(_index_bytes(schema_version=bad_sv))
                self.assertEqual(load_cached_registry(cache, trusted_root=root).status, "corrupt_cache")
            cache.write_bytes(b"{broken")
            self.assertEqual(load_cached_registry(cache, trusted_root=root).status, "corrupt_cache")
            with self.assertRaises(AcpRegistryError):
                save_cached_registry(root / "bad.json", b"{broken", trusted_root=root)
            self.assertFalse((root / "bad.json").exists())
            subdir = root / "subdir"
            subdir.mkdir()
            for bad in (subdir, root / ".." / "escape.json"):
                with self.assertRaises(AcpRegistryError):
                    save_cached_registry(bad, _index_bytes(), trusted_root=root)
                with self.assertRaises(AcpRegistryError):
                    load_cached_registry(bad, trusted_root=root)

    @unittest.skipIf(os.name == "nt", "POSIX permissions only")
    def test_posix_cache_permissions_symlinks_hardlinks_and_win_mode_sim(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, cache = Path(tmp), Path(tmp) / "nested" / "registry.json"
            saved = save_cached_registry(cache, _index_bytes(), trusted_root=root)
            self.assertEqual((stat.S_IMODE(os.lstat(saved).st_mode), stat.S_IMODE(os.lstat(cache.parent).st_mode)), (0o600, 0o700))
            real = save_cached_registry(root / "ok.json", _index_bytes(), trusted_root=root)
            sym_t, dangling, sym_d, hard = root / "sym.json", root / "dangling.json", root / "symdir", root / "hard.json"
            os.symlink(real, sym_t)
            os.symlink(root / "missing.json", dangling)
            os.symlink(root, sym_d)
            os.link(real, hard)
            shared, world = root / "shared", root / "world"
            for d, mode in ((shared, 0o755), (world, 0o777)):
                d.mkdir(mode=mode)
                os.chmod(d, mode)
            for bad in (sym_t, dangling, sym_d / "x.json", hard, shared / "x.json", world / "x.json"):
                with self.subTest(save_bad=bad.name), self.assertRaises(AcpRegistryError):
                    save_cached_registry(bad, _index_bytes(), trusted_root=root)
            self.assertEqual((stat.S_IMODE(os.lstat(shared).st_mode), stat.S_IMODE(os.lstat(world).st_mode)), (0o755, 0o777))
            for bad in (sym_t, dangling, sym_d / "ok.json", hard, world / "ok.json"):
                with self.subTest(load_bad=bad.name), self.assertRaises(AcpRegistryError):
                    load_cached_registry(bad, trusted_root=root)
            nested_priv = world / "private_0700"
            nested_priv.mkdir(mode=0o700)
            os.chmod(nested_priv, 0o700)
            for use_root in (None, root):
                with self.assertRaises(AcpRegistryError):
                    save_cached_registry(nested_priv / "registry.json", _index_bytes(), trusted_root=use_root)
                with self.assertRaises(AcpRegistryError):
                    load_cached_registry(nested_priv / "registry.json", trusted_root=use_root)
            self.assertEqual(stat.S_IMODE(os.lstat(world).st_mode), 0o777)
            win_root = root.resolve()
            win_cache, win_sym = win_root / "world" / "win_nested" / "registry.json", win_root / "sym.json"
            real_lstat, real_fstat = os.lstat, os.fstat
            def _win_stat(fn, arg):
                st = fn(arg)
                mode = (stat.S_IFMT(st.st_mode) | (0o777 if stat.S_ISDIR(st.st_mode) else 0o666)) if not stat.S_ISLNK(st.st_mode) else st.st_mode
                return os.stat_result((mode, *st[1:]))
            with mock.patch("code_mower.acp.registry.sys.platform", "win32"), mock.patch("code_mower.acp.registry.os.lstat", side_effect=lambda p: _win_stat(real_lstat, p)), mock.patch("code_mower.acp.registry.os.fstat", side_effect=lambda fd: _win_stat(real_fstat, fd)):
                save_cached_registry(win_cache, _index_bytes(), trusted_root=win_root)
                self.assertEqual(load_cached_registry(win_cache, trusted_root=win_root).status, "loaded")
                with self.assertRaises(AcpRegistryError):
                    load_cached_registry(win_sym, trusted_root=win_root)
                with self.assertRaises(AcpRegistryError):
                    save_cached_registry(win_sym, _index_bytes(), trusted_root=win_root)
                junc_dir = win_root / "junc"
                junc_dir.mkdir(mode=0o700)
                with mock.patch("code_mower.acp.registry.os.path.isjunction", create=True, side_effect=lambda p: Path(p) == junc_dir):
                    with self.assertRaises(AcpRegistryError):
                        save_cached_registry(junc_dir / "registry.json", _index_bytes(), trusted_root=win_root)
                    with self.assertRaises(AcpRegistryError):
                        load_cached_registry(junc_dir / "registry.json", trusted_root=win_root)
                class _ReparseStat:
                    def __init__(self, st: os.stat_result, is_reparse: bool) -> None:
                        self.st_mode, self.st_nlink, self.st_uid, self.st_size = st.st_mode, st.st_nlink, st.st_uid, st.st_size
                        self.st_file_attributes = 0x0400 if is_reparse else 0
                with mock.patch("code_mower.acp.registry.os.lstat", side_effect=lambda p: _ReparseStat(_win_stat(real_lstat, p), Path(p) == junc_dir)):
                    with self.assertRaises(AcpRegistryError):
                        save_cached_registry(junc_dir / "registry.json", _index_bytes(), trusted_root=win_root)
                    with self.assertRaises(AcpRegistryError):
                        load_cached_registry(junc_dir / "registry.json", trusted_root=win_root)

    def test_lock_materialization_and_drift_detection(self) -> None:
        idx = parse_registry_index(_index_bytes(_entry(), _entry(agent_id="nodig", sha256=None)))
        e1, e2 = idx.get_entry("demo-acp"), idx.get_entry("nodig")
        assert e1 is not None and e2 is not None
        lock = materialize_lock_record(e1, platform="darwin-arm64", role="reviewer", model="claude-sonnet-4")
        self.assertEqual((lock.schema, lock.authority_granted, lock.to_json()), (ACP_LOCK_RECORD_SCHEMA, False, materialize_lock_record(e1, platform="darwin-arm64", role="reviewer", model="claude-sonnet-4").to_json()))
        d = json.loads(lock.to_json())
        self.assertEqual((d["agent_id"], d["model"], d["version"], d["adapter_version"], d["transport"], d["substrate"], d["role"], d["authority_granted"]), ("demo-acp", "claude-sonnet-4", "1.2.3", "0.4.1", "acp_stdio", "local_process", "reviewer", False))
        self.assertEqual((materialize_lock_record(e2, platform="darwin-arm64").integrity_status, materialize_lock_record(e2, platform="linux-x86_64").sha256), ("unverified_missing_digest", DIGEST_B))
        for kw in ({"platform": "win32-x86_64"}, {"platform": "darwin-arm64", "role": "admin"}):
            with self.assertRaises(AcpRegistryError):
                materialize_lock_record(e1, **kw)
        with self.assertRaises(AcpRegistryError):
            AcpLockRecord(**{**lock.__dict__, "authority_granted": True})
        clean = detect_lock_drift(lock, e1, platform="darwin-arm64")
        self.assertEqual((clean.drifted, clean.reasons, clean.requalification_required, clean.authority_granted), (False, (), False, False))
        for patch, plat, reason in (({"version": "1.2.4", "platforms": {"darwin-arm64": {"argv": ["uvx", "demo-acp==1.2.4", "--acp"]}}}, "darwin-arm64", "version_changed"), ({"adapter_version": "0.4.2"}, "darwin-arm64", "adapter_version_changed"), ({"transport": "acp"}, "darwin-arm64", "transport_changed"), ({"distribution_kind": "binary", "platforms": {"darwin-arm64": {"argv": ["/usr/local/bin/demo-acp", "--stdio"]}}}, "darwin-arm64", "distribution_kind_changed"), ({"platforms": {"darwin-arm64": {"argv": ["uvx", "demo-acp==1.2.3", "--strict"]}}}, "darwin-arm64", "argv_changed"), ({"platforms": {"linux-x86_64": {"argv": ["uvx", "demo-acp==1.2.3"]}}}, "darwin-arm64", "platform_removed"), ({"sha256": DIGEST_B}, "darwin-arm64", "sha256_changed"), ({"sha256": None}, "darwin-arm64", "integrity_status_changed")):
            rep = detect_lock_drift(lock, parse_registry_index(_index_bytes(_entry(**patch))).entries[0], platform=plat)
            with self.subTest(reason=reason):
                self.assertTrue(rep.drifted and rep.requalification_required and not rep.authority_granted and reason in rep.reasons and lock.version == "1.2.3")
        with self.assertRaises(AcpRegistryError):
            detect_lock_drift(lock, parse_registry_index(_index_bytes(_entry(agent_id="other-acp"))).entries[0], platform="darwin-arm64")


if __name__ == "__main__":
    unittest.main()
