"""Phase 12: Cross-project gist links — add / sibling / boot-import / list / rm / stale / path deps."""

import contextlib
import importlib.metadata
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest.mock
from collections.abc import Iterator
from pathlib import Path

from harness import Bridge, Kernel, assert_eq, assert_true, content_text

from repld import gist_cmd, gist_deps, gist_git, gist_lint, gists
from repld import gist_links as g


def phase_12_gist_links(kernel: Kernel) -> None:
    """Link a gist from another project: manifest, sibling co-link, boot import, prune, path deps."""
    del kernel  # every check here boots its own kernel or needs none
    _link_manifest_and_boot()
    _manifest_failure_modes()
    _dep_install_tty_gate()
    _parse_pkg_name_checks()
    _is_importable_fallback()
    _deps_dir_on_path()
    _fetch_checks()
    _git_gist_checks()
    _git_clone_ladder()
    _exec_skips_bind()
    _path_deps()
    _lint_deps_rule()
    _lint_shape_rule()
    _lint_legacy_rule()
    _lint_unreadable_file()
    _lint_skill_rules()
    _lint_served_summary()
    _lint_served_skill()
    _lint_unserved_skill_shapes()
    _lint_shadowed_skill_dir()
    _lint_unserved_description()
    _first_sight_dep_scan()
    _lint_scope()
    _registry_summary_already_here_check()
    _linked_sibling_deps_check()
    _add_link_repld_import_warning_check()
    _package_gists()


@contextlib.contextmanager
def _scratch(prefix: str) -> Iterator[Path]:
    tmp = Path(tempfile.mkdtemp(prefix=prefix))
    try:
        yield tmp
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


@contextlib.contextmanager
def _scratch_gists(prefix: str) -> Iterator[Path]:
    """A fresh `<tmp>/gists` — `path:` and `.` deps resolve against `<tmp>`."""
    with _scratch(prefix) as tmp:
        src = tmp / "gists"
        src.mkdir()
        yield src


@contextlib.contextmanager
def _registry(entries: dict[str, dict[str, str]]) -> Iterator[None]:
    """Stand in for the central gist registry for the block."""
    orig = gists.registry
    gists.registry = lambda: entries
    try:
        yield
    finally:
        gists.registry = orig


def _entries(src: Path, *names: str) -> dict[str, dict[str, str]]:
    return {
        n: {"path": str(src / f"{n}.py"), "project": str(src.parent)} for n in names
    }


def _source_project(other: Path) -> Path:
    """`other/gists` with `widget` (imports `sib`), `sib`, and a dep-declaring `needy`."""
    src = other / "gists"
    src.mkdir(parents=True)
    (src / "sib.py").write_text('"""Sibling gist."""\nVALUE = 7\n')
    (src / "widget.py").write_text(
        '"""Widget gist."""\nimport sib\n\n\ndef val():\n    return sib.VALUE\n'
    )
    (src / "needy.py").write_text(
        '"""Needy gist."""\n__repld_deps__ = ["repld_phantom_pkg_xyz"]\n'
    )
    return src


def _link_manifest_and_boot() -> None:
    """add → manifest with sibling → a fresh kernel imports it → rm keeps the sibling."""
    with (
        _scratch("repld-link-src-") as other,
        _scratch("repld-link-proj-") as proj,
    ):
        src = _source_project(other)
        gd = proj / "gists"
        with _registry(_entries(src, "widget", "needy")):
            targets = dict(g.link_targets("widget"))
            assert_true(
                set(targets) == {"widget", "sib"},
                f"link_targets includes sibling (got {sorted(targets)})",
            )
            print("  ✓ link_targets follows same-dir sibling import")

            g.add_link("widget", gd)
            manifest = json.loads((gd / ".links").read_text())
            assert_true(
                set(manifest) == {"widget", "sib"},
                f"manifest has widget + sib (got {sorted(manifest)})",
            )
            print("  ✓ gist add records target + sibling in ./gists/.links")

            # --- a co-linked sibling may not steal a name already linked ---
            # The manifest is a flat name->path map, so `add` pulling in a
            # sibling called `sib` from somewhere else used to repoint the
            # existing entry and report it as nothing but "+ siblings: sib" —
            # silently breaking the gist that was already linked against it.
            # `new` and `fetch` both refuse this scope; the command that writes
            # the manifest did not.
            with _scratch("repld-link-other2-") as elsewhere_root:
                elsewhere = elsewhere_root / "gists"
                elsewhere.mkdir()
                (elsewhere / "sib.py").write_text('"""A different sib entirely."""\n')
                raised = ""
                with _registry(
                    {**_entries(src, "widget", "needy"), **_entries(elsewhere, "sib")}
                ):
                    try:
                        g.add_link("sib", gd)
                    except FileExistsError as exc:
                        raised = str(exc)
            assert_true(
                "already linked" in raised,
                f"relinking a linked name to a different file is refused (got {raised!r})",
            )
            assert_eq(
                json.loads((gd / ".links").read_text())["sib"],
                str((src / "sib.py").resolve()),
                "and the manifest still points at the original",
            )
            print("  ✓ add refuses to repoint a name another linked gist depends on")

            # --- scan_deps surfaces a linked gist's declared dependency ---
            g.add_link("needy", gd)
            missing = gist_deps.scan_deps(paths=[src / "needy.py"])
            assert_true(
                any("repld_phantom_pkg_xyz" in d.requirement for d in missing),
                f"scan_deps surfaces linked dep (got {[d.requirement for d in missing]})",
            )
            g.remove_link("needy", gd)  # drop it so the boot kernel doesn't prompt
            print("  ✓ scan_deps(paths=) surfaces linked gist deps")

        # --- boot a fresh kernel in the project: linked gist imports + sibling resolves ---
        sub = Kernel(proj)
        b = Bridge(proj)
        try:
            b.handshake()
            resp = b.exec("import widget\nprint('VAL=', widget.val())")
            text = content_text(resp)
            assert_true(
                "VAL= 7" in text,
                f"linked gist imports at boot + sibling resolves (got {text!r})",
            )
            assert_true(
                "Widget gist." not in text and "def val" not in text,
                f"importing a gist prints no API listing (got {text!r})",
            )
            print(
                "  ✓ linked gist imports at kernel boot, sibling resolves, no API printed"
            )
        finally:
            b.close()
            sub.stop()

        # --- rm drops the target, keeps the shared sibling ---
        assert_true(g.remove_link("widget", gd), "remove_link returns True")
        remaining = json.loads((gd / ".links").read_text())
        assert_eq(sorted(remaining), ["sib"], "rm keeps shared sibling")
        print("  ✓ gist rm drops target, leaves shared sibling")


def _manifest_failure_modes() -> None:
    """Corrupt manifest, a registry path that's gone, and a linked source that's gone."""
    with (
        _scratch("repld-link-src-") as other,
        _scratch("repld-link-proj-") as proj,
    ):
        src = _source_project(other)
        gd = proj / "gists"
        try:
            with _registry(_entries(src, "widget")):
                g.add_link("widget", gd)

                # --- corrupt manifest: read raises, add refuses, boot warns — never clobbered ---
                links_path = gd / ".links"
                good = links_path.read_text()
                links_path.write_text('{"widget": \n')  # truncated JSON
                raised = False
                try:
                    g.read_links(gd)
                except ValueError:
                    raised = True
                assert_true(raised, "read_links raises on corrupt manifest")
                raised = False
                try:
                    g.add_link("widget", gd)
                except ValueError:
                    raised = True
                assert_true(raised, "add_link refuses on corrupt manifest")
                assert_eq(
                    links_path.read_text(),
                    '{"widget": \n',
                    "corrupt manifest not clobbered",
                )
                g._load_links(gd)  # warns on stderr, loads nothing, doesn't raise
                assert_eq(dict(g._linked), {}, "corrupt manifest loads no links")
                links_path.write_text(good)
                print("  ✓ corrupt manifest → loud error, add refuses, never clobbered")

            # --- registry entry whose file is gone: add errors instead of false success ---
            with _registry(_entries(src, "ghost")):
                raised = False
                try:
                    g.link_targets("ghost")
                except LookupError as e:
                    raised = True
                    assert_true(
                        "gone" in str(e), f"error says the file is gone (got {e!r})"
                    )
                assert_true(raised, "link_targets raises on gone registry path")
                print("  ✓ gone registry path → LookupError, not silent empty link")

            # --- stale: delete the source, load skips it, rm --stale prunes it ---
            shutil.rmtree(other)
            g._load_links(gd)
            assert_eq(dict(g._linked), {}, "stale links skipped at load")
            dropped = g.remove_stale_links(gd)
            assert_eq(
                sorted(dropped),
                ["sib", "widget"],
                "remove_stale_links drops the dead entries",
            )
            assert_eq(json.loads((gd / ".links").read_text()), {}, "manifest emptied")
            print("  ✓ stale link skipped at load + pruned by rm --stale")
        finally:
            g._linked.clear()


def _dep_install_tty_gate() -> None:
    """Installing is gated on a real tty.

    Every auto-spawned kernel runs headless with stdin on /dev/null, where
    readline() returns "" — which a [Y/n] prompt would otherwise read as
    consent, so a linked gist's __repld_deps__ would get resolved and
    installed with nobody watching.
    """
    needy = [gist_deps._DepInfo("repld_phantom_pkg_xyz", ["needy"])]
    orig_stdin = sys.__stdin__
    orig_run = subprocess.run
    calls: list[list[str]] = []

    def _spy(cmd, *a, **kw):
        calls.append(cmd)
        raise AssertionError("install_deps shelled out without consent")

    class _FakeStdin:
        def __init__(self, tty: bool, answer: str = "") -> None:
            self._tty = tty
            # "" is what /dev/null gives you, and what a bare Enter gives.
            self.answer = answer
            self.reads = 0

        def isatty(self) -> bool:
            return self._tty

        def readline(self) -> str:
            self.reads += 1
            return self.answer

    try:
        subprocess.run = _spy
        sys.__stdin__ = _FakeStdin(tty=False)
        assert_true(not gist_deps._can_prompt(), "no tty → cannot prompt")
        assert_eq(gist_deps._prompt_dep_selection(needy), [], "no tty → declines")
        assert_eq(gist_deps.install_deps(needy), False, "no tty → installs nothing")
        assert_eq(calls, [], "no tty → never reached the installer")

        # The guard must be a tty check, not a blanket refusal: at a real
        # terminal a bare Enter still means yes.
        sys.__stdin__ = _FakeStdin(tty=True)
        assert_true(gist_deps._can_prompt(), "tty → can prompt")
        assert_eq(
            gist_deps._prompt_dep_selection(needy),
            needy,
            "tty + bare Enter → consent preserved",
        )

        # RUNLOG break 33: a "no" at boot was asked again by each gist import.
        sys.__stdin__ = refuser = _FakeStdin(tty=True, answer="n\n")
        assert_eq(gist_deps.install_deps(needy), False, "a no installs nothing")
        assert_eq(gist_deps.install_deps(needy), False, "…and neither does a rescan")
        assert_eq(refuser.reads, 1, "a declined requirement is asked for once")
        respelled = [gist_deps._DepInfo("repld_phantom_pkg_xyz>=1.0", ["other"])]
        assert_eq(gist_deps.install_deps(respelled), False, "another spelling of it")
        assert_eq(refuser.reads, 1, "…is the same package, not asked for again")
        other = [gist_deps._DepInfo("repld_phantom_other_xyz", ["needy"])]
        assert_eq(gist_deps.install_deps(needy + other), False, "a new one is declined")
        assert_eq(refuser.reads, 2, "…after being asked about, alone")
        assert_eq(calls, [], "no never reached the installer")
    finally:
        subprocess.run = orig_run
        sys.__stdin__ = orig_stdin
        gist_deps._declined.clear()
    print("  ✓ headless kernel declines gist-dep install; a tty still consents")
    print("  ✓ a gist dep declined at a prompt is not asked for again")


def _parse_pkg_name_checks() -> None:
    """_parse_pkg_name splits at the earliest specifier."""
    pkg = gist_deps._parse_pkg_name
    assert_eq(pkg("foo>=1.0,!=1.2"), "foo", "multi-clause req")
    assert_eq(pkg("bar~=2.0"), "bar", "single-specifier req")
    assert_eq(pkg("baz"), "baz", "bare package name")
    assert_eq(pkg("httpx[http2]>=0.27"), "httpx", "extras + specifier")
    assert_eq(pkg("httpx[http2]"), "httpx", "bare extras")
    print("  ✓ _parse_pkg_name handles multi-clause requirements and extras")


def _is_importable_fallback() -> None:
    """_is_importable falls back to a distribution's real import name
    (e.g. pyyaml -> yaml) instead of reporting it missing forever."""
    orig_pd = importlib.metadata.packages_distributions
    importlib.metadata.packages_distributions = lambda: {
        "json": ["phantom-dist-match"],  # stdlib, always importable
        "no_such_module_xyz": ["phantom-dist-nomatch"],
    }
    gist_deps._dist_to_import = None
    try:
        assert_true(
            gist_deps._is_importable("phantom-dist-match"),
            "falls back to the distribution's real import name",
        )
        assert_true(
            not gist_deps._is_importable("phantom-dist-nomatch"),
            "still missing when neither the name nor its import name resolves",
        )
    finally:
        importlib.metadata.packages_distributions = orig_pd
        gist_deps._dist_to_import = None
    print("  ✓ _is_importable falls back to the distribution's real import name")


def _deps_dir_on_path() -> None:
    """The shared gist-deps dir is keyed by interpreter version and goes on
    sys.path under *any* prefix. It used to be added only inside the uv tool
    venv, which hid every installed gist dep from a kernel that bind.py had
    re-execed into a `uv run` overlay."""
    orig_deps_root = gist_deps._DEPS_ROOT
    with _scratch("repld-link-deps-") as root:
        try:
            gist_deps._DEPS_ROOT = root / "shared-deps"
            expected = f"py{sys.version_info[0]}.{sys.version_info[1]}"
            assert_eq(gist_deps._deps_dir().name, expected, "deps dir is version-keyed")
            assert_eq(
                gist_deps._manifest_path().parent,
                gist_deps._deps_dir(),
                "manifest lives inside the versioned dir",
            )

            d = str(gist_deps._deps_dir())
            gist_deps.ensure_deps_on_path()
            assert_true(d not in sys.path, "absent dir isn't added to sys.path")

            gist_deps._deps_dir().mkdir(parents=True)
            marker = "/repld-fake-project-site-packages"
            sys.path.insert(0, marker)
            gist_deps.ensure_deps_on_path()
            assert_true(
                d in sys.path, "existing deps dir is added regardless of prefix"
            )
            assert_true(
                sys.path.index(d) > sys.path.index(marker),
                "appended, not prepended — the project's own packages win",
            )
            gist_deps.ensure_deps_on_path()
            assert_eq(sys.path.count(d), 1, "idempotent across repeat calls")
            sys.path.remove(d)
            sys.path.remove(marker)
            print("  ✓ gist-deps dir: version-keyed, ungated, appended, idempotent")

            # --- an editable dep (`__repld_deps__ = ["."]`) installs as a bare
            # `.pth` and no package directory, so the dir has to go on the path
            # via addsitedir. A plain sys.path.append left exactly the one dep
            # form that exists for the unbound case unimportable. ---
            src_tree = root / "editable-src"
            src_tree.mkdir()
            (gist_deps._deps_dir() / "probe.pth").write_text(f"{src_tree}\n")
            gist_deps.ensure_deps_on_path()
            assert_true(
                str(src_tree) in sys.path,
                ".pth in the deps dir is processed, not just listed",
            )
            sys.path.remove(str(src_tree))
            sys.path.remove(d)
            print("  ✓ editable gist deps resolve — .pth files are processed")
        finally:
            gist_deps._DEPS_ROOT = orig_deps_root


def _exec_skips_bind() -> None:
    """`repld exec` must not pay for a bind: it resolves a lock path and talks
    IPC, and the code runs in the kernel, which is already bound."""
    from repld import cli

    assert_true(
        "exec" not in cli.BINDING_COMMANDS,
        f"exec doesn't re-exec through uv (got {sorted(cli.BINDING_COMMANDS)})",
    )
    assert_true("bridge" in cli.BINDING_COMMANDS, "...but bridge still does")
    print("  ✓ only kernel-running commands bind to the project interpreter")


def _path_deps() -> None:
    """`path:` deps — resolution, idempotence, a missing target, and the
    finder tier that gives them gist-style reload without gist side effects."""
    with _scratch_gists("repld-link-pathdep-") as src:
        vendor = src.parent / "vendor" / "mylib"
        vendor.mkdir(parents=True)
        (vendor / "common.py").write_text("VALUE = 42\n")
        (src / "pathdep.py").write_text(
            '"""Path-dep gist."""\n__repld_deps__ = ["path:vendor/mylib"]\n'
        )
        missing = gist_deps.scan_deps(paths=[src / "pathdep.py"])
        assert_eq(missing, [], "path: dep produces no installable _DepInfo")
        resolved_str = str(vendor.resolve())
        assert_true(resolved_str in sys.path, "path: dep prepended to sys.path")
        print("  ✓ path: dep resolves relative to project root, lands on sys.path")

        # --- idempotent: a second gist declaring the same path doesn't duplicate it ---
        (src / "pathdep2.py").write_text(
            '"""Second path-dep gist."""\n__repld_deps__ = ["path:vendor/mylib"]\n'
        )
        gist_deps.scan_deps(paths=[src / "pathdep2.py"])
        assert_eq(
            sys.path.count(resolved_str), 1, "path: dep not duplicated in sys.path"
        )
        sys.path.remove(resolved_str)
        print("  ✓ path: dep is idempotent across multiple declaring gists")

        # --- missing path: dep warns instead of crashing, no _DepInfo produced ---
        (src / "ghostdep.py").write_text(
            '"""Missing path-dep gist."""\n__repld_deps__ = ["path:vendor/nope"]\n'
        )
        missing = gist_deps.scan_deps(paths=[src / "ghostdep.py"])
        assert_eq(missing, [], "missing path: dep produces no _DepInfo, doesn't raise")
        print("  ✓ missing path: dep warns instead of crashing")

        # --- path: dep modules get gist-style mtime auto-reload, without the
        # gist-registry/API-summary side effects a real gist import triggers ---
        try:
            finder = gists._GistFinder(
                []
            )  # empty gist dirs — only the path-dep tier fires
            common_path = (vendor / "common.py").resolve()
            spec = finder.find_spec("common", None)
            assert_true(
                spec is not None, "finder resolves 'common' via a path: dep dir"
            )
            assert_eq(
                gists._managed.get("common"),
                common_path,
                "tracked under the resolved path",
            )
            assert_true(
                "common" in gists._path_dep_modules, "flagged as a path-dep module"
            )

            registered_before = set(gists._registered)
            hook = gists._GistImportHook(lambda *a, **k: None)
            hook("common")
            assert_eq(
                gists._registered,
                registered_before,
                "path-dep import doesn't write to the gist registry",
            )
            print("  ✓ path: dep import skips _register() side effects")

            common_path.write_text("VALUE = 99\n")
            sys.modules["common"] = types.ModuleType("common")  # a prior import
            gists._check_reload("common")
            assert_true(
                "common" not in sys.modules,
                "changed path-dep module evicted like a gist",
            )
            print("  ✓ path: dep modules get gist-style mtime auto-reload")
        finally:
            sys.modules.pop("common", None)
            gists._managed.pop("common", None)
            gists._mtimes.pop("common", None)
            gists._path_dep_modules.discard("common")
            gist_deps._path_dep_dirs.discard(resolved_str)


def _lint_deps_rule() -> None:
    """gist lint's deps rule: what must not fire, and that it still does."""

    def _deps(path: Path) -> list:
        return [f for f in gist_lint.lint_file(path) if f.rule == "deps"]

    with _scratch_gists("repld-link-lint-") as src:
        # --- path: dep suppresses the deps rule's false positive ---
        (src.parent / "vendor" / "mylib").mkdir(parents=True)
        (src.parent / "vendor" / "mylib" / "common.py").write_text("VALUE = 42\n")
        (src / "usespath.py").write_text(
            '"""Uses vendored common."""\n'
            '__repld_deps__ = ["path:vendor/mylib"]\n'
            "from common import VALUE\n"
        )
        deps_findings = _deps(src / "usespath.py")
        assert_eq(
            deps_findings,
            [],
            f"path: dep suppresses deps finding (got {deps_findings})",
        )
        print("  ✓ gist lint: path: dep suppresses false-positive deps finding")

        # --- a declaration is a *distribution* name, an import is a *module*
        # name. Comparing them directly flagged correctly-declared gists
        # (pillow/PIL, resvg-py/resvg_py). Neither package is installed for
        # the test run, so this pins the static tiers specifically. ---
        (src / "aliased.py").write_text(
            '"""Aliased deps."""\n'
            '__repld_deps__ = ["pillow>=12", "resvg-py>=0.3"]\n'
            "import resvg_py\n"
            "from PIL import Image\n"
        )
        aliased = _deps(src / "aliased.py")
        assert_eq(aliased, [], f"dist-vs-import names reconciled (got {aliased})")

        # --- a try/except ImportError import is a soft dependency by
        # construction; demanding a __repld_deps__ entry for it defeats the
        # point. The fallback import in the handler is *not* guarded. ---
        (src / "optional.py").write_text(
            '"""Optional deps."""\n'
            "try:\n"
            "    import repld_phantom_soft_xyz\n"
            "except ImportError:\n"
            "    repld_phantom_soft_xyz = None\n"
            "try:\n"
            "    from repld_phantom_tuple_xyz import thing\n"
            "except (ValueError, ModuleNotFoundError):\n"
            "    thing = None\n"
            "try:\n"
            "    import repld_phantom_broad_xyz\n"
            "except Exception:\n"
            "    repld_phantom_broad_xyz = None\n"
        )
        soft = _deps(src / "optional.py")
        assert_eq(soft, [], f"guarded imports aren't undeclared deps (got {soft})")

        (src / "fallback.py").write_text(
            '"""Fallback import in the handler is a hard dep."""\n'
            "try:\n"
            "    import json\n"
            "except ImportError:\n"
            "    import repld_phantom_fallback_xyz\n"
        )
        fb = _deps(src / "fallback.py")
        assert_eq(len(fb), 1, f"handler-body import is still flagged (got {fb})")
        assert_true(
            "repld_phantom_fallback_xyz" in fb[0].message,
            "...and it names the fallback package",
        )

        (src / "unguarded.py").write_text(
            '"""Try block that catches something unrelated."""\n'
            "try:\n"
            "    import repld_phantom_unguarded_xyz\n"
            "except ValueError:\n"
            "    pass\n"
        )
        ug = _deps(src / "unguarded.py")
        assert_eq(
            len(ug), 1, f"try that can't catch ImportError still flags (got {ug})"
        )
        print("  ✓ gist lint: guarded optional imports aren't undeclared deps")

        # --- the '.' self-dep resolves to the project's own package instead
        # of being skipped. Its own tmpdir — a pyproject.toml next to `src`
        # would change what the rest of this function sees. ---
        with _scratch_gists("repld-link-self-") as selfgists:
            (selfgists.parent / "pyproject.toml").write_text(
                '[project]\nname = "repld-self-dep-fixture"\nversion = "0"\n'
            )
            (selfgists / "usesself.py").write_text(
                '"""Uses its own project."""\n'
                '__repld_deps__ = ["."]\n'
                "from repld_self_dep_fixture import thing\n"
            )
            dot = _deps(selfgists / "usesself.py")
            assert_eq(dot, [], f"'.' dep resolves to the project package (got {dot})")

        # --- an underscore-prefixed file is hidden from gist listings but
        # still imports fine from the same directory, so it's a sibling for
        # the deps rule's purposes. ---
        (src / "_helper.py").write_text("VALUE = 1\n")
        (src / "usesprivate.py").write_text(
            '"""Uses a private sibling."""\nfrom _helper import VALUE\n'
        )
        priv = _deps(src / "usesprivate.py")
        assert_eq(priv, [], f"private sibling import isn't a deps finding (got {priv})")

        # --- ...and the rule still bites. Without this, any over-broad fix to
        # the above would turn the deps rule into a no-op silently. ---
        (src / "undeclared.py").write_text(
            '"""Undeclared dep."""\n'
            '__repld_deps__ = ["httpx>=0.27"]\n'
            "import httpx\n"
            "import repld_phantom_pkg_xyz\n"
        )
        undecl = _deps(src / "undeclared.py")
        assert_eq(len(undecl), 1, f"genuinely undeclared import still flagged {undecl}")
        assert_true(
            "repld_phantom_pkg_xyz" in undecl[0].message,
            "the finding names the undeclared package, not the declared one",
        )
        print("  ✓ gist lint: deps rule reconciles dist/import names, '.', privates")


def _lint_shape_rule() -> None:
    """The shape rule checks for an '->' and nothing more. The looseness is
    deliberate (`-> [DnsRecord(...)]`, `-> the new id`), so the message says
    arrow, not brace."""
    with _scratch_gists("repld-link-lint-") as src:
        (src / "prose.py").write_text(
            '"""Prose shape."""\n'
            "def fetch() -> dict:\n"
            '    """Fetch it. -> product id and title."""\n'
            "    return {}\n"
        )
        prose = [f for f in gist_lint.lint_file(src / "prose.py") if f.rule == "shape"]
        assert_eq(prose, [], f"prose '->' note satisfies the shape rule (got {prose})")
        print("  ✓ gist lint: shape rule accepts any '->' note, as its message says")


def _lint_legacy_rule() -> None:
    """Nothing reads __repld_tools__ and nothing warns about one at tool-call
    time, so the rule is the only thing that reports a file still carrying
    one. Asserted on what the message *tells you to do*, not on its wording —
    pinning a phrase makes the test fail on a rewording rather than on a
    behaviour change."""

    def _legacy(path: Path) -> list:
        return [f for f in gist_lint.lint_file(path) if f.rule == "legacy"]

    with _scratch_gists("repld-link-lint-") as src:
        (src / "oldtools.py").write_text(
            '"""Stale declaration."""\n'
            '__repld_tools__ = [{"name": "a", "description": "d"}]\n'
            "def _tool_a(query: str):\n"
            '    """Do a."""\n'
            "    return {}\n"
        )
        old = _legacy(src / "oldtools.py")
        assert_eq(len(old), 1, "legacy rule flags a stale __repld_tools__")
        assert_true(
            "__repld_tools__" in old[0].message and "_tool_" in old[0].message,
            f"finding names the dunder and the replacement (got {old[0].message!r})",
        )

        # The handler signature is deliberately not flagged: one dict
        # parameter is an ordinary object argument.
        (src / "dictparam.py").write_text(
            '"""One object argument."""\n'
            "def _tool_b(payload: dict):\n"
            '    """Do b. -> {ok}"""\n'
            "    return {}\n"
        )
        dictp = _legacy(src / "dictparam.py")
        assert_eq(dictp, [], f"a single dict param is not flagged (got {dictp})")

        (src / "typedtools.py").write_text(
            '"""Typed tools."""\n'
            "def _tool_c(query: str, limit: int = 10):\n"
            '    """Do c. -> {ok}"""\n'
            "    return {}\n"
        )
        typed = _legacy(src / "typedtools.py")
        assert_eq(typed, [], f"typed handler is not flagged (got {typed})")

        (src / "ignored.py").write_text(
            '"""Suppressed stale declaration."""\n'
            "__repld_tools__ = []  # gistlint: ignore=legacy\n"
            "def _tool_d(query: str):\n"
            '    """Do d."""\n'
            "    return {}\n"
        )
        supp = _legacy(src / "ignored.py")
        assert_eq(supp, [], f"gistlint: ignore=legacy suppresses it (got {supp})")
        print(
            "  ✓ gist lint: legacy rule names __repld_tools__ as removed, not stale sigs"
        )


def _lint_unreadable_file() -> None:
    """A file lint cannot even read must not abort the run. The default scope
    spans global + local + linked, so the offending file may sit in a project
    you never opened — a traceback there is unactionable."""
    with _scratch_gists("repld-link-lint-") as src:
        (src / "fine.py").write_text('"""Fine."""\n')
        (src / "binary.py").write_bytes(b'"""Doc."""\nX = "\xff\xfe not utf-8"\n')
        undecodable = gist_lint.lint_file(src / "binary.py")
        assert_eq(len(undecodable), 1, f"undecodable file -> one finding {undecodable}")
        assert_eq(undecodable[0].rule, "syntax", "reported under the syntax rule")
        assert_true(
            "cannot read" in undecodable[0].message,
            f"and says so (got {undecodable[0].message!r})",
        )
        mixed = gist_lint.lint_paths([src / "fine.py", src / "binary.py"])
        assert_true(
            any(f.rule == "syntax" for f in mixed),
            "lint_paths reports it rather than raising mid-list",
        )
        print("  ✓ gist lint: an unreadable file is a finding, not a traceback")


def _lint_skill_rules() -> None:
    """The `skill-*` rules on a handwritten `SKILL.md`, which an agent writes when the generated skill is too thin."""

    def rules(found: list[gist_lint.Finding]) -> list[tuple[str, int]]:
        return sorted((f.rule, f.line) for f in found if f.rule.startswith("skill"))

    with _scratch_gists("repld-link-skill-") as src:
        pkg = src / "weather"
        pkg.mkdir()
        (pkg / "__init__.py").write_text(
            '"""Weather lookups."""\n'
            "def weather_helper() -> None: ...\n"
            "def _tool_weather_now() -> str: ...\n"
            "def _tool_weather_week() -> str: ...\n"
            "def _tool_weather_alerts() -> str: ...\n"
        )
        (pkg / "SKILL.md").write_text(
            "---\n"
            "name: forecast\n"
            "description: Weather lookups.\n"
            "---\n"
            "\n"
            "- `weather_now()`: now.\n"
            "- `weather_week(days)`: the week.\n"
            "- `weather_alerts(region)`: alerts.\n"
            "\n"
            "Try `weather_radar()` or `mcp__repld__weather_gone`; `weather_helper()`,\n"
            "`weather_days`, `mcp__repld__browser_click` and `_tool_weather_now` are fine.\n"
            "~~~\n"
            "- `weather_fake()` in a fence is code, not prose\n"
            "~~~\n"
        )
        found = gist_lint.lint_paths([pkg / "__init__.py"])
        assert_eq(
            rules(found),
            [
                ("skill-description", 3),
                ("skill-name", 2),
                ("skill-tools", 6),
                ("skill-tools", 10),
                ("skill-tools", 10),
            ],
            f"name, use-when, restated list, two unknown tools {found}",
        )
        unknown = sorted(f.message for f in found if f.line == 10)
        assert_true(
            "weather_gone" in unknown[0] and "weather_radar" in unknown[1],
            f"each unknown tool named {unknown}",
        )

        (pkg / "SKILL.md").write_text(
            "---\n"
            "description: Weather lookups. Use when the user asks about rain.\n"
            "---\n"
            "\n"
            "- `weather_now`: only for today, never for planning.\n"
            "- `weather_week`: past tomorrow.\n"
            "- `weather_alerts`: before any outdoor plan.\n"
        )
        assert_eq(rules(gist_lint.lint_paths([pkg / "__init__.py"])), [], "clean")

        (pkg / "SKILL.md").write_text(
            "---\n"
            "description: Weather lookups.\n"
            "when_to_use: Use when the user asks about rain.\n"
            "---\n"
        )
        assert_eq(
            rules(gist_lint.lint_paths([pkg / "__init__.py"])),
            [],
            "a Use when in when_to_use counts",
        )

        (pkg / "SKILL.md").write_text("# Weather\n")
        no_desc = gist_lint.lint_paths([pkg / "__init__.py"])
        assert_true("docstring" in no_desc[0].message, f"falls back, says so {no_desc}")

        scaffold = src / "scaffolded"
        scaffold.mkdir()
        (scaffold / "SKILL.md").write_text(
            gist_cmd._SKILL_TEMPLATE.format(name="scaffolded")
        )
        assert_eq(
            rules(gist_lint.lint_paths([scaffold / "SKILL.md"])),
            [],
            "`gist new --skill`'s own SKILL.md passes",
        )

        (src / "dunder.py").write_text(
            '"""Dunder."""\n'
            "__repld_skill__ = {\n"
            '    "description": "What it is.",\n'
            '    "paths": "x",\n'
            '    "name": "other",\n'
            '    "bogus": 1,\n'
            '    "arguments": ["a"],\n'
            '    "user-invocable": False,\n'
            '    "model": "x",  # gistlint: ignore=skill-fields\n'
            '    "disable-model-invocation": "true",\n'
            '    "license": "MIT",\n'
            '    "body": """\n'
            "Call `dunder_gone()` first.\n"
            '""",\n'
            "}\n"
        )
        assert_eq(
            rules(gist_lint.lint_file(src / "dunder.py")),
            [
                ("skill-description", 2),
                ("skill-fields", 4),
                ("skill-fields", 5),
                ("skill-fields", 6),
                ("skill-fields", 7),
                ("skill-fields", 10),
                ("skill-tools", 13),
            ],
            "__repld_skill__: no use-when, an ignored field, name, an unknown key, "
            "a list, a string for a switch (under a suppressed line), a body naming "
            "a tool the gist lacks",
        )
        with (pkg / "__init__.py").open("a") as f:
            f.write('__repld_skill__ = {"description": "X. Use when y."}\n')
        beside = [
            f.message
            for f in gist_lint.lint_file(pkg / "__init__.py")
            if f.rule == "skill-fields"
        ]
        assert_true(
            len(beside) == 1 and "SKILL.md is served" in beside[0],
            f"__repld_skill__ beside a SKILL.md is reported as ignored {beside}",
        )

        (src / "shadowed.py").write_text('"""Shadowed."""\n')
        for bad in ("_private", "Bad.Name", "shadowed"):
            (src / bad).mkdir()
            (src / bad / "SKILL.md").write_text(
                "---\ndescription: X. Use when y.\n---\n"
            )
            found = gist_lint.lint_paths([src / bad / "SKILL.md"])
            assert_true(
                rules(found) == [("skill-name", 1)]
                and "never served" in found[0].message,
                f"{bad}: never served {found}",
            )
        long_body = "".join(f"- step {i}\n" for i in range(501))
        (pkg / "SKILL.md").write_text(
            "---\ndescription: Weather. Use when it rains.\n---\n\n" + long_body
        )
        found = gist_lint.lint_paths([pkg / "__init__.py"])
        assert_eq(
            [(f.rule, f.line) for f in found if f.rule == "skill-body"],
            [("skill-body", 4)],
            "a SKILL.md body past 500 lines",
        )
        (src / "longdunder.py").write_text(
            '"""Long."""\n'
            f'__repld_skill__ = {{"description": "X. Use when y.", "body": {long_body!r}}}\n'
        )
        assert_eq(
            rules(gist_lint.lint_file(src / "longdunder.py")),
            [("skill-body", 2)],
            "a __repld_skill__ body past 500 lines",
        )

        print(
            "  ✓ gist lint: skill-name, skill-description, skill-tools and skill-body on a "
            "SKILL.md, skill-fields on a __repld_skill__"
        )


def _lint_served_summary() -> None:
    """`skill-description` on the docstring summary a `~/.repld/gists` gist's model-invocable skill is served with."""
    sources = {
        "plain": '"""Weather lookups."""\n',
        "says_when": '"""Weather lookups. Use when it rains."""\n',
        "menu": '"""Weather."""\n__repld_skill__ = {"disable-model-invocation": True}\n',
        "own_desc": '"""Weather."""\n__repld_skill__ = {"description": "W. Use when y."}\n',
        "when_field": '"""Weather."""\n__repld_skill__ = {"when_to_use": "Use when y."}\n',
        "ignored": '"""Weather."""  # gistlint: ignore=skill-description\n',
        "_private": '"""Weather."""\n',
        "nodoc": "X = 1\n",
    }
    with _scratch_gists("repld-link-served-") as src:
        for name, text in sources.items():
            (src / f"{name}.py").write_text(text)

        def flagged() -> list[str]:
            return [
                name
                for name in sources
                if any(
                    f.rule == "skill-description"
                    for f in gist_lint.lint_file(src / f"{name}.py")
                )
            ]

        assert_eq(flagged(), [], "a project's gist is menu-only: not flagged")
        with unittest.mock.patch("repld.paths.global_gists_dir", return_value=src):
            assert_eq(
                flagged(), ["plain"], "user scope: only a summary that never says when"
            )
    print(
        "  ✓ gist lint: skill-description on a user-scope gist's served docstring summary"
    )


def _lint_served_skill() -> None:
    """`docstring` and `skill-name` on a public gist that serves no skill, so no `api.md`."""
    sources = {
        "nodoc": "X = 1\n",
        "blank": '"""\n"""\nX = 1\n',
        "documented": '"""Weather lookups."""\n',
        "skilldesc": '__repld_skill__ = {"description": "W. Use when y."}\n',
        "ignored": "X = 1  # gistlint: ignore=docstring\n",
        "_private": "X = 1\n",
        "exec": '"""Runs things."""\n',
        "browser": '"""Browses."""\n',
        "peers": '"""Peers."""\n',
        "gists": '"""Gists."""\n',
    }
    with _scratch_gists("repld-link-unserved-") as src:
        for name, text in sources.items():
            (src / f"{name}.py").write_text(text)
        found = {
            name: sorted(
                f.rule
                for f in gist_lint.lint_file(src / f"{name}.py")
                if f.rule in ("docstring", "skill-name")
            )
            for name in sources
        }
        b = Bridge(src.parent)
        try:
            listed = b.call("skills/list", {}, timeout=30)["result"]["skills"]
        finally:
            b.close()
    served = {s["uri"]: s["frontmatter"].get("description") for s in listed}
    assert_eq(
        served.get("skill://skilldesc/SKILL.md"),
        "W. Use when y.",
        "a gist with only a __repld_skill__ description is served as a skill",
    )
    assert_eq(
        {name: rules for name, rules in found.items() if rules},
        {
            "nodoc": ["docstring"],
            "blank": ["docstring"],
            "exec": ["skill-name"],
            "browser": ["skill-name"],
            "peers": ["skill-name"],
            "gists": ["skill-name"],
        },
        "only a public gist with no summary, or one named like a built-in skill",
    )
    print(
        "  ✓ gist lint: docstring and skill-name on a gist that serves no skill; "
        "a skill description alone serves one"
    )


def _lint_unserved_skill_shapes() -> None:
    """A package with a `SKILL.md` and no description or docstring, an invalid name, and a code-free dir named like a built-in skill: each served no skill, each named by lint."""
    with _scratch_gists("repld-link-unserved-shapes-") as src:
        pkg = src / "bare_pkg"
        pkg.mkdir()
        (pkg / "__init__.py").write_text("X = 1\n")
        (pkg / "SKILL.md").write_text("---\nuser-invocable: true\n---\nBody.\n")
        (src / "BadName.py").write_text('"""Has a summary."""\n')
        long_name = "g" * 70
        invalid = ("a__b", "trail_", long_name)
        for name in invalid:
            (src / f"{name}.py").write_text('"""Has a summary."""\n')
        user = src.parent / "user_gists"
        (user / "peers").mkdir(parents=True)
        (user / "peers" / "SKILL.md").write_text(
            "---\ndescription: Mine. Use when x.\n---\nBody.\n"
        )
        with unittest.mock.patch("repld.paths.global_gists_dir", return_value=user):
            peers_found = [
                (f.rule, f.message)
                for f in gist_lint.lint_paths([user / "peers" / "SKILL.md"])
                if f.rule == "skill-name"
            ]
        builtin_dir = src / "exec"
        builtin_dir.mkdir()
        (builtin_dir / "SKILL.md").write_text(
            "---\ndescription: Mine. Use when x.\n---\nBody.\n"
        )
        found = {
            label: [
                (f.rule, f.message)
                for f in gist_lint.lint_paths([path])
                if f.rule in ("docstring", "skill-name", "skill-description")
            ]
            for label, path in {
                "bare_pkg": pkg / "__init__.py",
                "BadName": src / "BadName.py",
                "exec": builtin_dir / "SKILL.md",
                **{name: src / f"{name}.py" for name in invalid},
            }.items()
        }
        bare_found = gist_lint.lint_paths([pkg / "__init__.py"])
        b = Bridge(src.parent)
        try:
            listed = b.call("skills/list", {}, timeout=30)["result"]["skills"]
        finally:
            b.close()
    served = {s["uri"]: s["frontmatter"].get("description") for s in listed}
    assert_true(
        "skill://bare-pkg/SKILL.md" not in served
        and not any("badname" in u.lower() for u in served),
        f"neither the bare package nor BadName is served ({sorted(served)})",
    )
    assert_true(
        not any(f"skill://{n.replace('_', '-')}/SKILL.md" in served for n in invalid),
        f"no invalid name is served ({sorted(served)})",
    )
    assert_true(
        served.get("skill://exec/SKILL.md") != "Mine. Use when x.",
        "a code-free exec dir does not replace the built-in skill",
    )
    assert_true(
        [(f.rule, f.path.name) for f in bare_found]
        == [("skill-description", "SKILL.md")],
        f"the bare package: one skill-description, on its SKILL.md ({bare_found})",
    )
    assert_true(
        all("never served" in m or "serves no skill" in m for _, m in found["bare_pkg"])
        and not any("summary is served" in m for _, m in found["bare_pkg"]),
        f"the bare package's findings say it is not served ({found['bare_pkg']})",
    )
    assert_eq(
        [rule for rule, _ in found["BadName"]],
        ["skill-name"],
        "a gist with an invalid skill name",
    )
    assert_eq(
        [rule for rule, _ in found["exec"]],
        ["skill-name"],
        "a code-free dir named like a built-in skill",
    )
    for name in invalid:
        assert_true(
            [rule for rule, _ in found[name]] == ["skill-name"]
            and "not a valid skill name" in found[name][0][1],
            f"{name}.py: skill-name, not a valid skill name ({found[name]})",
        )
    assert_true(
        len(peers_found) == 1 and "repld's own skills" in peers_found[0][1],
        f"a user-scope code-free peers dir: skill-name, repld's own ({peers_found})",
    )
    print(
        "  ✓ gist lint: a bare package with a SKILL.md, BadName.py, a__b.py, trail_.py, "
        "a 70-character name and a code-free exec dir, none served, each named; "
        "a user-scope peers dir named as repld's own"
    )


def _lint_shadowed_skill_dir() -> None:
    """A code-free skill dir whose name something else takes first, in its own dir or from another scope: one `skill-name` on its `SKILL.md` naming the taker, a cold bridge agreeing on who serves the name."""
    with _scratch_gists("repld-link-shadowed-") as src:
        home = src.parent / "home"
        user = home / ".repld" / "gists"
        user.mkdir(parents=True)
        for d, name in (
            (src, "my-tool"),
            (src, "dup_dir"),
            (src, "dup-dir"),
            (src, "held"),
            (user, "cross-tool"),
            (user, "both"),
            (src, "both"),
        ):
            (d / name).mkdir()
            (d / name / "SKILL.md").write_text(
                f"---\ndescription: Dir {d.name} {name}. Use when x.\n---\nBody.\n"
            )
        # Identical copies build equal skills: only the source tells them apart.
        for d, name in (
            (src, "twin"),
            (src, "twin_dir"),
            (src, "twin-dir"),
            (user, "twin"),
        ):
            (d / name).mkdir()
            (d / name / "SKILL.md").write_text(
                "---\ndescription: Twin. Use when x.\n"
                "disable-model-invocation: true\n---\nBody.\n"
            )
        (src / "my_tool.py").write_text('"""Gist my_tool."""\n')
        (src / "cross_tool.py").write_text('"""Gist cross_tool."""\n')
        (src / "held.py").write_text("X = 1\n")
        takers: dict[Path, Path | None] = {
            src / "my-tool": src / "my_tool.py",
            src / "dup_dir": src / "dup-dir" / "SKILL.md",
            src / "dup-dir": None,
            src / "held": src / "held.py",
            user / "cross-tool": src / "cross_tool.py",
            user / "both": src / "both" / "SKILL.md",
            src / "both": None,
            src / "twin_dir": src / "twin-dir" / "SKILL.md",
            src / "twin-dir": None,
            user / "twin": src / "twin" / "SKILL.md",
            src / "twin": None,
        }
        with (
            unittest.mock.patch("repld.paths.global_gists_dir", return_value=user),
            unittest.mock.patch("repld.paths.local_gists_dir", return_value=src),
        ):
            found = {d: gist_lint.lint_paths([d / "SKILL.md"]) for d in takers}
            held_gist = [f.rule for f in gist_lint.lint_paths([src / "held.py"])]
        cache = subprocess.run(
            ["uv", "cache", "dir"], capture_output=True, text=True, check=True
        ).stdout.strip()
        b = Bridge(src.parent, env={"HOME": str(home), "UV_CACHE_DIR": cache})
        try:
            listed = b.call("skills/list", {}, timeout=30)["result"]["skills"]
        finally:
            b.close()
    for d, taker in takers.items():
        got = [(f.rule, f.path, f.message) for f in found[d]]
        if taker is None:
            assert_eq(got, [], f"{d}: serves its own name")
            continue
        assert_true(
            len(got) == 1
            and got[0][:2] == ("skill-name", d / "SKILL.md")
            and f"{taker} takes" in got[0][2]
            and "never served" in got[0][2],
            f"{d}: one skill-name naming {taker} ({got})",
        )
    assert_eq(held_gist, ["docstring"], "held.py: docstring, why it serves nothing")
    served = {s["uri"]: s["frontmatter"].get("description") for s in listed}
    assert_eq(
        {
            n: served.get(f"skill://{n}/SKILL.md")
            for n in ("my-tool", "dup-dir", "held", "cross-tool", "both", "twin-dir")
        },
        {
            "my-tool": "Gist my_tool.",
            "dup-dir": "Dir gists dup-dir. Use when x.",
            "held": None,
            "cross-tool": "Gist cross_tool.",
            "both": "Dir gists both. Use when x.",
            "twin-dir": "Twin. Use when x.",
        },
        "the bridge serves each name from the taker lint names",
    )
    print(
        "  ✓ gist lint: a code-free skill dir shadowed by my_tool.py, by a sibling "
        "dup-dir, by a held.py serving nothing, and from user scope by a project gist "
        "or dir, identical copies included: one skill-name naming the taker, the "
        "bridge agreeing"
    )


def _lint_unserved_description() -> None:
    """A gist that serves no skill is reported for why, never for the quality of a description nobody is shown, the why suppressed or not."""
    sources = {
        "emptydesc": '__repld_skill__ = {"description": ""}\n',
        "quietdesc": (
            '# gistlint: ignore=docstring\n__repld_skill__ = {"description": ""}\n'
        ),
        "bad__desc": '"""Bad."""\n__repld_skill__ = {"description": "No when."}\n',
        "nowhen": '"""Doc."""\n__repld_skill__ = {"description": "No when."}\n',
    }
    with _scratch_gists("repld-link-unserved-desc-") as src:
        for name, text in sources.items():
            (src / f"{name}.py").write_text(text)
        found = {
            name: sorted(f.rule for f in gist_lint.lint_paths([src / f"{name}.py"]))
            for name in sources
        }
        b = Bridge(src.parent)
        try:
            listed = b.call("skills/list", {}, timeout=30)["result"]["skills"]
        finally:
            b.close()
    assert_eq(
        found,
        {
            "emptydesc": ["docstring"],
            "quietdesc": [],
            "bad__desc": ["skill-name"],
            "nowhen": ["skill-description"],
        },
        "an unserved gist: only why; a served one still held to Use when",
    )
    uris = {s["uri"] for s in listed}
    assert_true(
        "skill://nowhen/SKILL.md" in uris
        and not {"skill://emptydesc/SKILL.md", "skill://quietdesc/SKILL.md"} & uris
        and not any("bad" in u for u in uris),
        f"served: nowhen only ({sorted(uris)})",
    )
    print(
        "  ✓ gist lint: emptydesc.py and an invalid name report only why they serve "
        "nothing, a suppressed why brings no description finding back"
    )


def _first_sight_dep_scan() -> None:
    """A gist created after boot gets __repld_deps__ checked the moment it's
    first imported, not just on a later edit."""
    scanned: list[list[Path] | None] = []
    orig_scan_deps = gist_deps.scan_deps
    gist_deps.scan_deps = lambda paths=None: (
        scanned.append(paths),
        orig_scan_deps(paths=paths),
    )[1]
    with _scratch_gists("repld-link-fresh-") as src:
        try:
            (src / "freshgist.py").write_text('"""Fresh gist."""\nVALUE = 1\n')
            finder = gists._GistFinder([src])
            spec = finder.find_spec("freshgist", None)
            assert_true(spec is not None, "finder resolves the new gist")
            assert_eq(len(scanned), 1, "first sight of a new gist triggers a dep scan")
            finder.find_spec("freshgist", None)  # already tracked -- no rescan
            assert_eq(
                len(scanned), 1, "already-managed gist isn't rescanned on find_spec"
            )
        finally:
            gist_deps.scan_deps = orig_scan_deps
            gists._managed.pop("freshgist", None)
            gists._mtimes.pop("freshgist", None)
    print(
        "  ✓ first-sight dep scan: new gist checked on first import, not rescanned after"
    )


def _lint_scope() -> None:
    """Which files get checked at all. Unlike the rule tests, these drive
    discovery (and the CLI), so they need the module's gist dirs, $HOME and
    cwd pointed somewhere known -- all restored in the finally so nothing
    leaks into later phases."""
    orig_dirs = gists._installed_dirs
    orig_linked = dict(g._linked)
    orig_path = list(sys.path)
    orig_home = os.environ.get("HOME")
    orig_cwd = os.getcwd()
    finder = next((f for f in sys.meta_path if isinstance(f, gists._GistFinder)), None)
    orig_finder_dirs = finder._dirs if finder is not None else None
    scope = Path(tempfile.mkdtemp(prefix="repld-link-scope-"))
    try:
        sd = scope / "gists"
        sd.mkdir()
        (sd / "pub.py").write_text('"""Public gist."""\nVALUE = 1\n')
        privtext = '"""Private helper."""\nimport repld_phantom_pkg_xyz\n'
        (sd / "_priv.py").write_text(privtext)
        gists._installed_dirs = [sd]
        g._linked.clear()

        assert_eq(
            [p.name for p in gists._iter_gist_files()],
            ["pub.py"],
            "privates stay out of the default iteration",
        )
        assert_eq(
            sorted(p.name for p in gists._iter_gist_files(include_private=True)),
            ["_priv.py", "pub.py"],
            "include_private=True yields them",
        )

        # --- a private is linted like a public gist: it is imported for real ---
        priv_rules = sorted(f.rule for f in gist_lint.lint_file(sd / "_priv.py"))
        assert_eq(priv_rules, ["deps"], f"private: deps {priv_rules}")
        print("  ✓ gist lint: privates checked")

        # --- a private helper's __repld_deps__ is a real declaration: it's
        # imported by its siblings, so scan_deps has to see it ---
        (sd / "_deps.py").write_text(
            '"""Private with deps."""\n__repld_deps__ = ["repld_phantom_priv_xyz"]\n'
        )
        missing = gist_deps.scan_deps()
        assert_true(
            any("repld_phantom_priv_xyz" in d.requirement for d in missing),
            f"scan_deps sees a private's deps (got {[d.requirement for d in missing]})",
        )
        (sd / "_deps.py").unlink()

        # --- link_targets co-links siblings with no public/private check,
        # so a private can land in the manifest. It must not then surface
        # as a gist -- the linked branch used to have no filter at all ---
        outside = scope / "elsewhere"
        outside.mkdir()
        (outside / "_shared.py").write_text('"""Shared private."""\nV = 1\n')
        g._linked["_shared"] = outside / "_shared.py"
        assert_true(
            "_shared.py" not in [p.name for p in gists._iter_gist_files()],
            "co-linked private isn't listed as a gist",
        )
        assert_true(
            "_shared.py"
            in [p.name for p in gists._iter_gist_files(include_private=True)],
            "...but stays reachable for deps + lint",
        )
        g._linked.clear()
        print("  ✓ co-linked private stays out of gist listings")

        # --- --local: a dirty *global* gist must not fail this project's
        # gate. $HOME is redirected so _gist_lint's hardcoded
        # ~/.repld/gists resolves into the fixture. ---
        (sd / "_priv.py").unlink()  # leave ./gists clean
        globaldir = scope / ".repld" / "gists"
        globaldir.mkdir(parents=True)
        (globaldir / "bad.py").write_text(
            '"""Bad gist."""\nimport repld_phantom_pkg_xyz\n'
        )
        os.environ["HOME"] = str(scope)
        os.chdir(scope)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc_local = gist_cmd._gist_lint(["--local"])
            rc_all = gist_cmd._gist_lint([])
            rc_reject = gist_cmd._gist_lint(["--local", "bad"])
            rc_unknown = gist_cmd._gist_lint(["nosuch_gist_xyz"])
        assert_eq(rc_local, 0, f"--local passes on a clean ./gists\n{buf.getvalue()}")
        assert_eq(rc_all, 1, "default run still fails on the dirty global gist")
        refused = buf.getvalue()
        assert_true(
            rc_reject == 1 and "'bad' is not a local gist" in refused,
            f"--local rejects a name resolving outside ./gists\n{refused}",
        )
        assert_true(
            rc_unknown == 1 and "'nosuch_gist_xyz' not found" in refused,
            f"an unknown name is a not-found, not a usage error\n{refused}",
        )
        print("  ✓ gist lint --local scopes to ./gists, rejects outside names")

        # --- a skill directory with no code is in scope and found by name ---
        (sd / "notes").mkdir()
        (sd / "notes" / "SKILL.md").write_text("# Notes\n\nNo frontmatter.\n")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc_scope = gist_cmd._gist_lint(["--local"])
            rc_named = gist_cmd._gist_lint(["--local", "notes"])
        out = buf.getvalue()
        assert_eq((rc_scope, rc_named), (1, 1), f"code-free skill linted\n{out}")
        assert_eq(out.count("[skill-description]"), 2, f"by scope and by name\n{out}")
        shutil.rmtree(sd / "notes")
        (sd / "bad").mkdir()
        (sd / "bad" / "SKILL.md").write_text("# Bad\n")
        with contextlib.redirect_stdout(io.StringIO()):
            rc_shadow = gist_cmd._gist_lint(["--local", "bad"])
        assert_eq(rc_shadow, 1, "--local finds ./gists/bad/SKILL.md over global bad.py")
        shutil.rmtree(sd / "bad")
        print("  ✓ gist lint: a skill directory with no code is in scope and by name")
    finally:
        os.chdir(orig_cwd)
        if orig_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = orig_home
        gists._installed_dirs = orig_dirs
        if finder is not None and orig_finder_dirs is not None:
            finder._dirs = orig_finder_dirs
        g._linked.clear()
        g._linked.update(orig_linked)
        sys.path[:] = orig_path
        shutil.rmtree(scope, ignore_errors=True)


def _fetch_checks() -> None:
    """`repld gist fetch` — ref parsing, and the write/collision rules.

    The network call is stubbed. What can break here is which id a URL resolves
    to and where the file is allowed to land; hitting GitHub would test neither
    and would skip silently without a network, reporting green. Runs in its own
    project and its own fake HOME so it cannot disturb the linked-gist state the
    rest of the phase is still using.
    """
    parse = gist_cmd._parse_gist_ref
    gid = "bad64ef5b7e413c5c9abcc8ac0a59ca8"
    for ref in (
        gid,
        f"https://gist.github.com/{gid}",
        f"https://gist.github.com/angelsen/{gid}",
        f"https://gist.githubusercontent.com/angelsen/{gid}/raw/abc/hybel.py",
    ):
        assert_eq(parse(ref), gid, f"gist ref resolves: {ref[:46]}")
    for bad in ("https://example.com/evil.py", "https://github.com/a/b", "nope", ""):
        try:
            parse(bad)
        except ValueError:
            continue
        raise AssertionError(f"accepted a non-gist ref: {bad!r}")
    print("  ✓ gist fetch: gist ids parse, anything else is refused")

    root = Path(tempfile.mkdtemp(prefix="repld-fetch-"))
    proj, home = root / "proj", root / "home"
    (home / ".repld" / "gists").mkdir(parents=True)
    proj.mkdir()
    stub = ("Fixture gist", {"probe_fetched.py": '"""A probe -> dict."""\nX = 1\n'})
    orig_fetch, orig_home, cwd = gist_cmd._fetch_gist, Path.home, os.getcwd()
    try:
        gist_cmd._fetch_gist = lambda _id, timeout=20.0: stub
        Path.home = staticmethod(lambda: home)
        os.chdir(proj)
        fetch = lambda *a: _quiet(gist_cmd._gist_fetch, list(a))

        assert_eq(fetch(gid), 0, "fetch writes into ./gists")
        body = (proj / "gists" / "probe_fetched.py").read_text()
        assert_true(
            body.startswith(f"# source: https://gist.github.com/{gid}\n"),
            "header names the source",
        )
        assert_true(
            body.endswith('"""A probe -> dict."""\nX = 1\n'),
            "content follows the header verbatim",
        )

        assert_eq(fetch(gid), 1, "a second fetch refuses rather than clobbering")
        assert_eq(fetch(gid, "--force"), 0, "--force overwrites")
        assert_eq(
            (proj / "gists" / "probe_fetched.py").read_text().count("# source:"),
            1,
            "--force doesn't stack headers",
        )

        # All three ways a name can already resolve for a kernel booted here.
        assert_eq(fetch(gid, "--global"), 1, "--global refuses a locally-present name")
        assert_eq(
            fetch(gid, "--global", "--name", "probe_global"),
            0,
            "--global writes to ~/.repld/gists",
        )
        assert_true(
            (home / ".repld" / "gists" / "probe_global.py").is_file(),
            "the global file landed in the global dir",
        )
        assert_eq(
            fetch(gid, "--name", "probe_global"),
            1,
            "local fetch refuses a globally-present name",
        )
        g.write_links(proj / "gists", {"probe_linked": str(root / "probe_linked.py")})
        assert_eq(
            fetch(gid, "--name", "probe_linked"),
            1,
            "fetch refuses a name that is already linked",
        )

        assert_eq(fetch(gid, "--name", "not-an-identifier"), 2, "--name must import")
        assert_eq(fetch(gid, "--name"), 2, "--name without a value is an error")
        assert_eq(fetch(gid, "--nope"), 2, "unknown flag is an error")
        assert_eq(fetch(), 2, "no ref is an error")

        gist_cmd._fetch_gist = lambda _id, timeout=20.0: ("", {})
        assert_eq(
            fetch(gid, "--name", "probe_empty"), 1, "a gist with no .py files errors"
        )
        print("  ✓ gist fetch: header, --force, --name, and all three collision scopes")
    finally:
        gist_cmd._fetch_gist = orig_fetch
        Path.home = orig_home
        os.chdir(cwd)
        shutil.rmtree(root, ignore_errors=True)


def _git(cwd: Path, *args: str) -> str:
    """Run git in *cwd* for a fixture and fail on a non-zero exit. -> stdout"""
    r = subprocess.run(
        [
            "git",
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.test",
            "-c",
            "commit.gpgsign=false",
            "-C",
            str(cwd),
            *args,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return r.stdout.strip()


def _make_remote(root: Path, name: str, files: dict[str, str]) -> Path:
    """A bare repo `<root>/<name>.git` whose one commit holds *files*."""
    work = root / f"{name}-work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    for rel, body in files.items():
        (work / rel).write_text(body)
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "first")
    bare = root / f"{name}.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(work), str(bare)], check=True)
    return bare


def _state(path: Path) -> gist_git.RepoState:
    """The git state of a checkout the test knows exists."""
    state = gist_git.repo_state(path)
    assert state is not None, f"{path} is not a git checkout"
    return state


def _captured(fn, argv: list[str]) -> tuple[int, str]:
    """Run a gist subcommand and return (exit code, what it printed)."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = fn(argv)
    return code, buf.getvalue()


def _git_gist_checks() -> None:
    """`gist add` of a git source, the state `gist list` shows and `gist pull`, against local bare repos."""
    with _scratch("repld-gitgist-") as root:
        proj, home = root / "proj", root / "home"
        proj.mkdir()
        home.mkdir()
        remote = _make_remote(
            root, "probe_git", {"__init__.py": '"""A probe -> dict."""\nX = 1\n'}
        )
        plain = _make_remote(root, "plain", {"README.md": "no gist here\n"})
        leftovers = lambda: set(Path(tempfile.gettempdir()).glob("repld-gist-*"))
        before = leftovers()
        orig_home, cwd = Path.home, os.getcwd()
        try:
            Path.home = staticmethod(lambda: home)
            os.chdir(proj)
            add = lambda *a: _quiet(gist_cmd._gist_add, list(a))
            checkout = home / ".repld" / "gists" / "probe_git"

            assert_eq(add(str(remote)), 2, "no terminal and no --yes refuses")
            assert_eq(
                add(str(remote), "--yes", "--name", "a", "--name", "b"),
                2,
                "a repeated --name is refused",
            )
            assert_eq(
                add(str(remote), "--name", "--yes"),
                2,
                "--name takes the next word as its value, flag or not",
            )
            assert_true(not checkout.exists(), "a refused add clones nothing")
            assert_eq(add(str(remote), "--yes"), 0, "add clones into ~/.repld/gists")
            assert_true(
                (checkout / "__init__.py").is_file() and (checkout / ".git").exists(),
                "a real checkout landed",
            )
            assert_eq(add(str(remote), "--yes"), 1, "a second add refuses")
            assert_eq(
                add(str(remote), "--yes", "--local"),
                1,
                "--local refuses a name present globally",
            )
            assert_eq(
                add(str(remote), "--yes", "--local", "--name", "probe_local"),
                0,
                "--local clones into ./gists",
            )
            assert_true(
                (proj / "gists" / "probe_local" / "__init__.py").is_file(),
                "the local checkout landed",
            )
            assert_eq(
                add(str(plain), "--yes", "--name", "plain_one"),
                1,
                "a repo with no __init__.py or SKILL.md is refused",
            )
            assert_true(
                not (home / ".repld" / "gists" / "plain_one").exists(),
                "a refused repo is not kept",
            )
            assert_eq(
                add("probe_x", "--yes"),
                2,
                "git-only flags on a registry name are an error",
            )
            assert_eq(leftovers(), before, "no scratch clone is left behind")
            with (
                unittest.mock.patch("builtins.input", side_effect=EOFError),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                assert_true(
                    gist_cmd._ask_yes("Add it? ") is False,
                    "a closed stdin at the prompt reads as no",
                )
            with unittest.mock.patch("builtins.input", return_value="Y"):
                assert_true(gist_cmd._ask_yes("Add it? ") is True, "y is yes, any case")
            print(
                "  ✓ gist add: clones, refuses collisions and non-gists, leaves no scratch"
            )

            state = _state(checkout)
            assert_eq(
                (state.branch, state.dirty, state.ahead, state.behind),
                ("main", 0, 0, 0),
                "a fresh clone is clean and level",
            )
            (checkout / "__pycache__").mkdir()
            (checkout / "__pycache__" / "x.pyc").write_bytes(b"")
            assert_eq(
                _state(checkout).dirty,
                0,
                "an untracked __pycache__ is not uncommitted work",
            )
            fresh = root / "fresh"
            fresh.mkdir()
            _git(fresh, "init", "-q", "-b", "main")
            assert_eq(
                (_state(fresh).branch, _state(fresh).behind),
                ("main", None),
                "a repo with no commits still has its branch",
            )
            assert_true(
                gist_git.repo_state(proj) is None, "a plain directory has no state"
            )
            body = (checkout / "__init__.py").read_text()
            (checkout / "__init__.py").write_text(body + "Y = 2\n")
            assert_eq(_state(checkout).dirty, 1, "an edit reads as dirty")
            far = root / "far" / "gists" / "faraway.py"
            far.parent.mkdir(parents=True)
            far.write_text('"""Far away."""\n')
            row = lambda path: {
                "path": str(path),
                "description": "Registered elsewhere.",
                "project": str(root / "far"),
            }
            with _registry({"probe_git": row(far), "faraway": row(far)}):
                code, out = _captured(gist_cmd._gist_list, [])
                described = _captured(gist_cmd._gist_list, ["--linkable"])[1]
                miss = _captured(gist_cmd._gist_add, ["farawy"])
            assert_true(
                miss[0] == 1 and "did you mean faraway?" in miss[1],
                f"add of an unregistered name suggests the close one ({miss[1]!r})",
            )
            gone = _captured(gist_cmd._gist_rm, ["probe_git"])
            assert_true(
                gone[0] == 1 and f"a git checkout at {checkout}" in gone[1],
                f"rm of a cloned gist says where it is ({gone[1]!r})",
            )
            assert_true(
                checkout.exists()
                and "is not linked" in _captured(gist_cmd._gist_rm, ["nosuch"])[1],
                "rm deletes no checkout, and an unknown name is just not linked",
            )
            assert_true(
                code == 0 and "global (~/.repld/gists):" in out,
                "list shows the global section",
            )
            assert_true(
                "A probe -> dict."
                in next(l for l in out.splitlines() if l.split()[:1] == ["probe_git"]),
                "a gist with no class is listed by its docstring summary",
            )
            linkable = out.split("linkable (", 1)[1]
            assert_true(
                "faraway" in linkable and "probe_git" not in linkable,
                f"a name installed globally is not offered as linkable ({linkable!r})",
            )
            assert_true(
                "Registered elsewhere." not in linkable
                and "Registered elsewhere." in described.split("linkable (", 1)[1],
                f"linkable is names per project, described under --linkable ({linkable!r})",
            )
            assert_true(
                "1 dirty"
                in next(l for l in out.splitlines() if l.split()[:1] == ["probe_git"]),
                "list shows the dirty count on the gist",
            )
            code, out = _captured(gist_cmd._gist_pull, ["probe_git"])
            assert_true(
                code == 0 and "skipped: 1 uncommitted" in out,
                f"pull skips a dirty tree ({out!r})",
            )
            _git(checkout, "checkout", "-q", "--", "__init__.py")

            other = root / "other"
            subprocess.run(["git", "clone", "-q", str(remote), str(other)], check=True)
            (other / "__init__.py").write_text(body + "Z = 3\n")
            _git(other, "commit", "-q", "-am", "second")
            _git(other, "push", "-q", "origin", "main")
            assert_true(gist_git.fetch_state(checkout), "fetch reaches the remote")
            assert_eq(
                _state(checkout).behind,
                1,
                "a fetched upstream commit reads as behind",
            )
            code, out = _captured(gist_cmd._gist_pull, [])
            assert_true(
                code == 0 and "updated" in out and "second" in out,
                f"pull fast-forwards and names the commit ({out!r})",
            )
            assert_true(
                "Z = 3" in (checkout / "__init__.py").read_text(), "the files moved"
            )
            _, out = _captured(gist_cmd._gist_pull, ["probe_git"])
            assert_true("current" in out, "a second pull has nothing to do")

            (checkout / "local.py").write_text("L = 1\n")
            _git(checkout, "add", "-A")
            _git(checkout, "commit", "-q", "-m", "local")
            _git(other, "pull", "-q", "origin", "main")
            (other / "other.py").write_text("O = 1\n")
            _git(other, "add", "-A")
            _git(other, "commit", "-q", "-m", "remote")
            _git(other, "push", "-q", "origin", "main")
            code, out = _captured(gist_cmd._gist_pull, ["probe_git"])
            assert_true(
                code == 0 and "diverged (1 ahead, 1 behind)" in out,
                f"pull skips a diverged branch ({out!r})",
            )

            _git(checkout, "checkout", "-q", "--detach")
            _, out = _captured(gist_cmd._gist_pull, ["probe_git"])
            assert_true("detached HEAD" in out, "pull skips a detached HEAD")
            _git(checkout, "checkout", "-q", "main")

            assert_eq(
                _quiet(gist_cmd._gist_pull, ["nosuch"]),
                1,
                "an unknown name is an error",
            )
            _git(checkout, "remote", "set-url", "origin", str(root / "gone.git"))
            code, out = _captured(gist_cmd._gist_pull, ["probe_git"])
            assert_true(
                code == 1 and "failed" in out,
                f"an unreachable origin fails the pull ({out!r})",
            )
            print(
                "  ✓ gist list/pull: dirty, behind, fast-forward, diverged, detached, failed"
            )
        finally:
            Path.home = orig_home
            os.chdir(cwd)


def _git_clone_ladder() -> None:
    """`gist_git.clone`: git first, gh only on an auth refusal, the fix text otherwise (fake git and gh on PATH)."""
    real_git = shutil.which("git")
    with _scratch("repld-ladder-") as root:
        bin_dir, log = root / "bin", root / "calls.log"
        bin_dir.mkdir()
        (bin_dir / "git").write_text(
            f'#!/bin/sh\necho "git $*" >> "{log}"\n'
            'if [ "$1" = clone ]; then\n'
            f'  echo "prompt=$GIT_TERMINAL_PROMPT" >> "{log}"\n'
            '  case "$SHIM_GIT" in\n'
            "    auth) echo \"fatal: could not read Username for 'https://github.com': terminal prompts disabled\" >&2; exit 128;;\n"
            "    missing) echo \"fatal: repository 'https://github.com/a/b.git/' not found\" >&2; exit 128;;\n"
            "  esac\nfi\n"
            f'exec "{real_git}" "$@"\n'
        )
        (bin_dir / "gh").write_text(
            f'#!/bin/sh\necho "gh $*" >> "{log}"\n'
            'if [ "$1" = auth ]; then exit "${SHIM_GH_AUTH:-0}"; fi\n'
            'if [ "$1" = repo ]; then mkdir -p "$4"; echo \'"""x"""\' > "$4/__init__.py"; exit 0; fi\n'
            "exit 1\n"
        )
        for exe in bin_dir.iterdir():
            exe.chmod(0o755)
        saved = {k: os.environ.get(k) for k in ("PATH", "SHIM_GIT", "SHIM_GH_AUTH")}
        count = 0

        def run(
            ref: str, git_mode: str, gh_auth: str
        ) -> tuple[gist_git.CloneResult, str, Path]:
            nonlocal count
            count += 1
            log.write_text("")
            os.environ.update(
                PATH=f"{bin_dir}{os.pathsep}{saved['PATH']}",
                SHIM_GIT=git_mode,
                SHIM_GH_AUTH=gh_auth,
            )
            gist_git._gh_ready.cache_clear()
            dest = root / f"dest{count}"
            result = gist_git.clone(gist_git.parse_source(ref), dest, interactive=False)
            return result, log.read_text(), dest

        try:
            url = "https://github.com/angelsen/gist-gapi.git"
            r, calls, dest = run(url, "auth", "0")
            assert_true(
                r.ok and r.via == "gh" and (dest / "__init__.py").is_file(),
                "an auth refusal retries through gh",
            )
            assert_true(
                "prompt=0" in calls and "gh repo clone angelsen/gist-gapi" in calls,
                "git ran with prompts off, then gh",
            )
            r, calls, _ = run(url, "auth", "1")
            assert_true(
                not r.ok
                and "gh auth login" in r.message
                and "gh auth setup-git" in r.message,
                "gh logged out: the fix is named",
            )
            assert_true(
                "no access" in r.message and "gh repo clone" not in calls,
                "...and gh is not tried",
            )
            r, calls, _ = run(url, "missing", "0")
            assert_true(
                not r.ok and "not found" in r.message and "gh repo clone" not in calls,
                "a missing repo is not retried through gh",
            )
            r, calls, _ = run("angelsen/gist-gapi", "auth", "0")
            assert_true(
                r.ok and r.via == "gh" and "git clone" not in calls,
                "a shorthand with gh logged in goes through gh first",
            )
            r, calls, _ = run("angelsen/gist-gapi", "auth", "1")
            assert_true(
                not r.ok and "git clone" in calls and "gh repo clone" not in calls,
                "a shorthand with gh logged out falls to git",
            )
            r, calls, _ = run("https://gitlab.com/x/y.git", "auth", "0")
            assert_true(
                not r.ok and "gh repo clone" not in calls,
                "gh is only for GitHub sources",
            )
            print(
                "  ✓ gist clone ladder: git, gh on refusal, fix text, no gh for a missing repo or another host"
            )
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            gist_git._gh_ready.cache_clear()


def _add_link_repld_import_warning_check() -> None:
    """`repld gist add` warns when a linked file imports repld at module level.

    The exact failure that made a real gist read as broken once linked
    elsewhere: a module-level `import repld` used for one cosmetic call
    (`no_display()`) made the whole file kernel-only, and nothing said so
    until it was already linked into a different project. `add_link` now
    checks the resolved set (name + siblings) and warns to stderr —
    informational, doesn't refuse the link.
    """
    other = Path(tempfile.mkdtemp(prefix="repld-link-warn-src-"))
    proj = Path(tempfile.mkdtemp(prefix="repld-link-warn-proj-"))
    orig_registry = gists.registry
    try:
        (other / "bound.py").write_text(
            '"""Module-level import."""\nimport repld\nVALUE = 1\n'
        )
        (other / "portable.py").write_text(
            '"""Local guarded import."""\n'
            "def f():\n"
            "    import repld\n"
            "    return repld.no_display(1)\n"
        )
        gists.registry = lambda: {
            "bound": {"path": str(other / "bound.py"), "project": str(other)},
            "portable": {"path": str(other / "portable.py"), "project": str(other)},
        }
        gd = proj / "gists"

        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            g.add_link("bound", gd)
        assert_true(
            "imports repld at module level" in buf.getvalue(),
            f"module-level import repld warned (got {buf.getvalue()!r})",
        )

        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            g.add_link("portable", gd)
        assert_eq(buf.getvalue(), "", "function-local import repld: no warning")
        print("  ✓ add_link warns on a linked file's module-level `import repld`")
    finally:
        gists.registry = orig_registry
        shutil.rmtree(other, ignore_errors=True)
        shutil.rmtree(proj, ignore_errors=True)


def _quiet(fn, argv: list[str]) -> int:
    """Run a gist subcommand with its stdout swallowed — usage blocks are noise."""
    with contextlib.redirect_stdout(io.StringIO()):
        return fn(argv)


def _linked_sibling_deps_check() -> None:
    """gist lint's deps rule recognizes a linked sibling (./gists/.links), not
    just files in the linting gist's own directory.

    Regression: `_sibling_gist_names` only globbed the linting file's own
    directory, so a name only reachable through the manifest — exactly what
    `repld gist add` produces — read as an undeclared PyPI package. The
    real-world case: `triage.py`'s `from mcpclient import MCP`, with
    mcpclient.py linked in from an entirely different project.
    """
    linked_proj = Path(tempfile.mkdtemp(prefix="repld-lint-linked-src-"))
    proj = Path(tempfile.mkdtemp(prefix="repld-lint-linked-proj-"))
    try:
        (linked_proj / "mcpclient.py").write_text('"""A linked client."""\nVALUE = 1\n')
        gd = proj / "gists"
        gd.mkdir(parents=True)
        (gd / "triage.py").write_text(
            '"""Uses a linked gist."""\nfrom mcpclient import MCP\n'
        )
        g.write_links(gd, {"mcpclient": str(linked_proj / "mcpclient.py")})
        deps_findings = [
            f for f in gist_lint.lint_file(gd / "triage.py") if f.rule == "deps"
        ]
        assert_eq(
            deps_findings,
            [],
            f"a linked sibling isn't an undeclared dep (got {deps_findings})",
        )
        print("  ✓ gist lint: a linked sibling (.links) isn't an undeclared dep")
    finally:
        shutil.rmtree(linked_proj, ignore_errors=True)
        shutil.rmtree(proj, ignore_errors=True)


def _registry_summary_already_here_check() -> None:
    """`repld://gists/_registry` marks a name already resolvable here.

    Regression: the resource used to render a blanket "repld gist add <name>"
    for every registry entry, with no check against what this project could
    already import — so a name registered from another project but already
    present locally (or globally, or linked) read as something to link, and
    the only place that surfaced otherwise was `add`'s own collision refusal,
    after the fact.
    """
    orig_dirs = gists._installed_dirs
    orig_registry = gists.registry
    scope = Path(tempfile.mkdtemp(prefix="repld-registry-summary-"))
    try:
        sd = scope / "gists"
        sd.mkdir()
        (sd / "already_here.py").write_text('"""Already resolvable locally."""\n')
        gists._installed_dirs = [sd]
        gists.registry = lambda: {
            "already_here": {
                "path": "/somewhere/else/already_here.py",
                "project": "/somewhere/else",
                "last_used": "2026-01-01T00:00:00+00:00",
                "description": "seen elsewhere too",
            },
            "elsewhere_only": {
                "path": "/somewhere/else/elsewhere_only.py",
                "project": "/somewhere/else",
                "last_used": "2026-01-01T00:00:00+00:00",
                "description": "genuinely not here",
            },
        }
        summary = gists.registry_summary()
        lines = {
            ln.split()[0]: ln for ln in summary.splitlines() if ln.startswith("  ")
        }
        assert_true(
            "(already here)" in lines["already_here"],
            f"a locally-resolvable name is marked (got {lines['already_here']!r})",
        )
        assert_true(
            "(already here)" not in lines["elsewhere_only"],
            f"a genuinely-elsewhere name is not (got {lines['elsewhere_only']!r})",
        )
        print("  ✓ repld://gists/_registry marks a name already resolvable here")
    finally:
        gists._installed_dirs = orig_dirs
        gists.registry = orig_registry
        shutil.rmtree(scope, ignore_errors=True)


def _package_gists() -> None:
    """A package gist (`<name>/__init__.py`) links, collides, imports with its
    submodules from another project, reloads there, lints with its `__init__`'s
    deps covering a submodule, and is what `gist new --package` scaffolds."""
    with (
        _scratch("repld-pkg-src-") as other,
        _scratch("repld-pkg-proj-") as proj,
        _scratch("repld-pkg-clash-") as clash,
    ):
        src = other / "gists"
        (src / "kit").mkdir(parents=True)
        (src / "sib.py").write_text('"""Sibling gist."""\nVALUE = 1\n')
        (src / "kit" / "__init__.py").write_text(
            '"""Kit package."""\nfrom .core import val\n'
        )
        (src / "kit" / "core.py").write_text(
            "import sib\n\n\ndef val():\n    return 9\n"
        )
        (src / "kit" / "extra.py").write_text('NAME = "extra"\n')
        reg = {
            "kit": {"path": str(src / "kit" / "__init__.py"), "project": str(other)},
            **_entries(src, "sib"),
        }
        with _registry(reg):
            targets = dict(g.link_targets("kit"))
            assert_eq(sorted(targets), ["kit", "sib"], "a submodule's sibling co-links")
            (clash / "gists" / "kit").mkdir(parents=True)
            (clash / "gists" / "kit" / "__init__.py").write_text("")
            raised = ""
            try:
                g.add_link("kit", clash / "gists")
            except FileExistsError as exc:
                raised = str(exc)
            assert_true(
                "already exists locally" in raised,
                f"a local package of the same name refuses the link (got {raised!r})",
            )
            g.add_link("kit", proj / "gists")
        print(
            "  ✓ package gist: links by __init__.py, co-links a submodule's sibling, collides with a local package"
        )

        sub = Kernel(proj)
        b = Bridge(proj)
        try:
            b.handshake()
            code = "import kit, kit.extra\nprint('VAL=', kit.val(), kit.extra.NAME)"
            text = content_text(b.exec(code))
            assert_true(
                "VAL= 9 extra" in text, f"linked package + submodule (got {text!r})"
            )
            (src / "kit" / "core.py").write_text(
                "import sib\n\n\ndef val():\n    return 8\n"
            )
            text = content_text(b.exec(code))
            assert_true(
                "VAL= 8 extra" in text, f"linked submodule edit reloads (got {text!r})"
            )
        finally:
            b.close()
            sub.stop()
        print(
            "  ✓ package gist: linked package and its submodule import, a submodule edit reloads"
        )

    with _scratch_gists("repld-pkg-lint-") as gd:
        (gd / "lp").mkdir()
        (gd / "lp" / "__init__.py").write_text(
            '"""Lint package."""\n__repld_deps__ = ["phantomdist_xyz"]\n'
        )
        (gd / "lp" / "sub.py").write_text(
            "import phantomdist_xyz\nimport otherphantom_xyz\nfrom lp import sub\n"
        )
        findings = [
            f
            for f in gist_lint.lint_paths([gd / "lp" / "__init__.py"])
            if f.rule == "deps"
        ]
        assert_eq(
            [(f.path.name, f.message.split("'")[1]) for f in findings],
            [("sub.py", "otherphantom_xyz")],
            "a submodule is linted, covered by __init__'s deps and its own package name",
        )
        print(
            "  ✓ package gist: lint reads every submodule, __init__'s __repld_deps__ covers them"
        )

    with _scratch("repld-pkg-new-") as proj:
        cwd = Path.cwd()
        os.chdir(proj)
        try:
            assert_eq(
                _quiet(gist_cmd._gist_new, ["--package", "fresh"]), 0, "new --package"
            )
            assert_true(
                (proj / "gists" / "fresh" / "__init__.py").is_file(),
                "package scaffolded",
            )
            assert_eq(
                _quiet(gist_cmd._gist_new, ["fresh"]),
                1,
                "a module beside the package is refused",
            )
            _check_new_test(proj)
        finally:
            os.chdir(cwd)
        print(
            "  ✓ gist new --package scaffolds gists/<name>/__init__.py; a same-named module is refused"
        )
        print(
            "  ✓ gist new writes a passing tests/test_<name>.py only where pytest is declared, never over a file"
        )


def _check_new_test(proj: Path) -> None:
    """`gist new` in the cwd *proj* writes its test only for a project declaring pytest, keeps an existing one, and the test passes."""
    from repld.testing import installed

    tests = proj / "tests"
    assert_true(not tests.exists(), "no pytest declared: no test written")
    (proj / "pyproject.toml").write_text(
        '[project]\nname = "p"\nversion = "0"\n'
        '[dependency-groups]\ndev = ["pytest>=8", "repld-tool"]\n'
    )
    assert_eq(_quiet(gist_cmd._gist_new, ["probe"]), 0, "new with pytest declared")
    test = tests / "test_probe.py"
    assert_true(test.is_file(), "pytest declared: tests/test_<name>.py written")
    (tests / "test_mine.py").write_text("# mine\n")
    assert_eq(_quiet(gist_cmd._gist_new, ["mine"]), 0, "new beside a test file")
    assert_eq((tests / "test_mine.py").read_text(), "# mine\n", "existing test kept")
    spec = importlib.util.spec_from_file_location("test_probe", test)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
        with installed() as standin:
            mod.test_example(standin)
    finally:
        sys.path.remove(str((proj / "gists").resolve()))
        sys.modules.pop("probe", None)
