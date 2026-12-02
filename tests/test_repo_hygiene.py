"""Repository hygiene, link integrity, manifest SHA-256, and secret/safety guards."""

import hashlib
import json
import pathlib
import re
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent

MD_FILES = [
    REPO_ROOT / "README.md",
    REPO_ROOT / "env" / "README.md",
    REPO_ROOT / "env" / "HOST_INSTALL.md",
    REPO_ROOT / "docs" / "DEBIAN_EXECUTION_RUNBOOK.md",
    REPO_ROOT / "docs" / "TECHNICAL_THEORY_AND_EQUATIONS.md",
    REPO_ROOT / "data" / "raw" / "secondary" / "README.md",
]

LINK_RE = re.compile(r"(?<!!)\[[^\]]+\]\(([^)]+)\)")
FORBIDDEN_KEY_RE = re.compile(r"BEGIN [A-Z0-9 ]*PRIVATE KEY")
FORBIDDEN_TMP_RE = re.compile(r"""(?:^|[\s"'=])(/tmp/[A-Za-z0-9._-]+)""")
FORBIDDEN_PERSONAL_RE = re.compile(
    r"(?:"
    r"/home/[A-Za-z0-9._-]+"
    r"|\banima\b"
    r"|\btadevosyae\b"
    r"|\bcoventry\b"
    r"|\b601it\b"
    r"|\bsquip-lab\b"
    r"|\bkasprzyk\b"
    r"|\bpekala\b"
    r"|pękala"
    r"|\bwroclaw\b"
    r"|\bwarsaw\b"
    r"|master plan"
    r"|cu ethics"
    r")",
    re.IGNORECASE,
)


def _slugify_heading(title: str) -> str:
    s = re.sub(r"`([^`]+)`", r"\1", title.strip().lower())
    s = re.sub(r"[^\w\s-]", "", s)
    s = re.sub(r"\s+", "-", s)
    return s


def _extract_heading_anchors(text: str) -> set[str]:
    anchors: set[str] = set()
    counts: dict[str, int] = {}
    in_fence = False
    for line in text.splitlines():
        if line.strip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = re.match(r"^#{1,6}\s+(.+?)\s*$", line)
        if not m:
            continue
        base = _slugify_heading(m.group(1))
        idx = counts.get(base, 0)
        counts[base] = idx + 1
        anchors.add(base if idx == 0 else f"{base}-{idx}")
    return anchors


class TestRepoHygiene(unittest.TestCase):
    def test_gitignore_excludes_large_binaries_and_build_outputs(self) -> None:
        gi = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
        for required in (
            "bin/",
            "vms/*.qcow2",
            "vms/*.ext4",
            "*.dat",
            "data/raw/local_runs/*/*",
            "!data/raw/local_runs/*/manifest.json",
            "env/manifests/*",
            "!env/manifests/.gitkeep",
            "local/",
        ):
            self.assertIn(required, gi)

    def test_markdown_relative_links_and_anchors_resolve(self) -> None:
        for md_path in MD_FILES:
            self.assertTrue(md_path.exists(), msg=f"Missing doc: {md_path}")
            text = md_path.read_text(encoding="utf-8")
            in_fence = False
            for lineno, line in enumerate(text.splitlines(), start=1):
                if line.strip().startswith("```"):
                    in_fence = not in_fence
                    continue
                if in_fence:
                    continue
                for target in LINK_RE.findall(line):
                    if target.startswith(("http://", "https://", "mailto:")):
                        continue
                    rel_part, _, frag = target.partition("#")
                    dest = (md_path.parent / rel_part).resolve() if rel_part else md_path.resolve()
                    self.assertTrue(
                        dest.exists(),
                        msg=f"Broken link in {md_path.name}:{lineno} -> {target}",
                    )
                    if frag and dest.suffix == ".md":
                        anchors = _extract_heading_anchors(dest.read_text(encoding="utf-8"))
                        self.assertIn(
                            frag,
                            anchors,
                            msg=f"Broken anchor in {md_path.name}:{lineno} -> #{frag}",
                        )

    def test_no_private_keys_or_forbidden_disk_commands_in_scripts(self) -> None:
        scripts = [
            REPO_ROOT / "Makefile",
            REPO_ROOT / "env" / "bootstrap_host.sh",
            REPO_ROOT / "env" / "build_sched_core_kernel.sh",
            REPO_ROOT / "env" / "run_full_suite.sh",
            REPO_ROOT / "env" / "render_graphics.sh",
            REPO_ROOT / "env" / "labctl.py",
            REPO_ROOT / "analysis" / "trace_overlap_verifier.py",
            REPO_ROOT / "analysis" / "contention_analyzer.py",
            REPO_ROOT / "analysis" / "experiment_runner.py",
            REPO_ROOT / "analysis" / "infographic_generator.py",
        ]
        for path in scripts + MD_FILES:
            for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
                self.assertIsNone(
                    FORBIDDEN_KEY_RE.search(line),
                    msg=f"Private key marker found at {path.relative_to(REPO_ROOT)}:{lineno}",
                )

        # Shell scripts and documentation command examples must not use fixed /tmp/ paths or pkill.
        for script_path in (
            REPO_ROOT / "env" / "bootstrap_host.sh",
            REPO_ROOT / "env" / "build_sched_core_kernel.sh",
            REPO_ROOT / "env" / "run_full_suite.sh",
            REPO_ROOT / "env" / "render_graphics.sh",
        ):
            script_text = script_path.read_text(encoding="utf-8")
            for forbidden in ("parted", "mkfs", "debootstrap", "chroot", "grub-install"):
                self.assertNotIn(forbidden, script_text)
            self.assertIsNone(FORBIDDEN_TMP_RE.search(script_text))
            self.assertNotIn("pkill", script_text)

        for md_path in MD_FILES:
            for lineno, line in enumerate(md_path.read_text(encoding="utf-8").splitlines(), start=1):
                self.assertIsNone(
                    FORBIDDEN_TMP_RE.search(line),
                    msg=f"Fixed /tmp/ path found at {md_path.relative_to(REPO_ROOT)}:{lineno}",
                )

    def test_no_personal_or_academic_identifiers(self) -> None:
        audit_files = [
            p
            for p in REPO_ROOT.rglob("*")
            if p.is_file()
            and ".git" not in p.parts
            and "__pycache__" not in p.parts
            and not p.is_relative_to(REPO_ROOT / "local")
            and not (p.is_relative_to(REPO_ROOT / "env" / "manifests") and p.name != ".gitkeep")
            and not p.is_relative_to(REPO_ROOT / "figures")
            and not (
                p.is_relative_to(REPO_ROOT / "data" / "raw" / "local_runs")
                and p.name not in {"manifest.json", "cookie_audit.json"}
            )
            and p.name != "test_repo_hygiene.py"
            and p.suffix in {".c", ".py", ".sh", ".toml", ".md", ".csv", ".json", ".drawio", ".svg", ""}
        ]
        for path in audit_files:
            if path.name not in {"Makefile", "LICENSE", ".gitignore"} and path.suffix == "":
                continue
            for lineno, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), start=1):
                m = FORBIDDEN_PERSONAL_RE.search(line)
                self.assertIsNone(
                    m,
                    msg=f"Personal/academic identifier {m.group(0)!r} found at {path.relative_to(REPO_ROOT)}:{lineno}"
                    if m
                    else "",
                )

    def test_secondary_manifest_sha256_matches_files(self) -> None:
        sec_dir = REPO_ROOT / "data" / "raw" / "secondary"
        manifest = json.loads((sec_dir / "manifest.json").read_text(encoding="utf-8"))
        files = manifest.get("files", {})
        for req in (
            "squip_and_smt_channels.csv",
            "mitigation_overheads.csv",
            "divide_and_surrender_smt.csv",
            "divide_and_surrender_timings_10k.csv",
            "divide_and_surrender_accuracy_curve.csv",
            "scheduler_and_methodology_benchmarks.csv",
        ):
            self.assertIn(req, files)
        for name, expected in files.items():
            actual = hashlib.sha256((sec_dir / name).read_bytes()).hexdigest()
            self.assertEqual(actual, expected, msg=f"Checksum mismatch for {name}")

    def test_c_sources_present_and_free_of_tmp_paths(self) -> None:
        c_sources = [
            REPO_ROOT / "src" / "coresched_ctl.c",
            REPO_ROOT / "src" / "squip_probe.c",
            REPO_ROOT / "src" / "victim_workload.c",
            REPO_ROOT / "src" / "ptp_sync.c",
        ]
        for c_path in c_sources:
            self.assertTrue(c_path.is_file(), msg=f"Missing C source: {c_path}")
            for lineno, line in enumerate(c_path.read_text(encoding="utf-8").splitlines(), start=1):
                self.assertIsNone(
                    FORBIDDEN_TMP_RE.search(line),
                    msg=f"Fixed /tmp/ path found at {c_path.relative_to(REPO_ROOT)}:{lineno}",
                )

    def test_all_repository_markdown_files_are_audited(self) -> None:
        discovered = {
            p
            for p in REPO_ROOT.rglob("*.md")
            if ".git" not in p.parts
            and not p.is_relative_to(REPO_ROOT / "data" / "processed")
            and not p.is_relative_to(REPO_ROOT / "local")
            and not p.is_relative_to(REPO_ROOT / "figures")
        }
        self.assertEqual(discovered, set(MD_FILES))


if __name__ == "__main__":
    unittest.main()
