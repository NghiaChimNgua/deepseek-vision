"""CI feasibility probe for Apple Vision OCR (PyObjC) on GitHub-hosted macOS runners.

Research/feasibility script only; does not modify or extend ``deepseek_vision`` tools.
Runs Vision OCR in isolated child processes reusing ``deepseek_vision.pdf._page`` for
200 DPI PDFium rendering so pixels match v0.2.1.
"""

from __future__ import annotations

import argparse
import importlib.metadata as md
import json
import os
import platform
import re
import shutil
import statistics
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

# Pass limits declared before the first CI run.
FIRST_OCR_TIMEOUT_S = 120.0
NORMAL_CHILD_TIMEOUT_S = 20.0
MEMORY_LIMIT_BYTES = 2**30
OCR_DPI = 200
TARGET_REVISION = 3
TARGET_LANGUAGE = "en-US"
CLEAR_SCAN_MAX_CER = 0.02
CLEAR_SCAN_MAX_NUMBER_ERRORS = 0
BLANK_PAGE_MAX_OBS = 0

_PNG_SIG = b"\x89PNG\r\n\x1a\n"
_ALLOWLIST_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR")
_TIME_EXIT, _MEMORY_EXIT = 71, 72
_NUM_TOKEN_RE = re.compile(r"\(?[+\-\u2212\u2013]?[$€£¥]?\d[\d,./:-]*%?\)?")

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
MANIFEST_PATH = FIXTURES_DIR / "manifest.json"
BASELINE_PATH = FIXTURES_DIR / "baseline_macos_27_3_1.json"


# ---------------------------------------------------------------------------
# Child-side OCR helpers (executed only when invoked with --child)
# ---------------------------------------------------------------------------


def _png_dimensions(png_bytes: bytes) -> tuple[int, int]:
    if len(png_bytes) < 24 or not png_bytes.startswith(_PNG_SIG) or png_bytes[12:16] != b"IHDR":
        raise RuntimeError("Input image is not a valid PNG.")
    width, height = struct.unpack(">II", png_bytes[16:24])
    if width <= 0 or height <= 0:
        raise RuntimeError("Input PNG has invalid dimensions.")
    return width, height


def _ocr_png_bytes(
    png_bytes: bytes,
    *,
    language_correction: bool = False,
    uses_cpu_only: bool = False,
    revision: int = TARGET_REVISION,
) -> dict[str, Any]:
    width, height = _png_dimensions(png_bytes)
    import Foundation
    import objc
    import Vision

    with objc.autorelease_pool():
        data = Foundation.NSData.dataWithBytes_length_(png_bytes, len(png_bytes))
        handler = Vision.VNImageRequestHandler.alloc().initWithData_options_(data, None)
        if handler is None:
            raise RuntimeError("Vision could not initialize image request handler.")

        request = Vision.VNRecognizeTextRequest.alloc().init()
        request.setRevision_(revision)
        request.setRecognitionLevel_(Vision.VNRequestTextRecognitionLevelAccurate)
        request.setRecognitionLanguages_([TARGET_LANGUAGE])
        request.setUsesLanguageCorrection_(bool(language_correction))
        if uses_cpu_only:
            request.setUsesCPUOnly_(True)

        t0 = time.perf_counter()
        ok, error = handler.performRequests_error_([request], None)
        ocr_s = time.perf_counter() - t0

        if not ok or error is not None:
            domain = str(error.domain()) if error is not None else "unknown"
            code = int(error.code()) if error is not None else -1
            desc = str(error.localizedDescription()) if error is not None else "unknown error"
            raise RuntimeError(f"Vision OCR failed ({domain} code={code}): {desc}")

        observations: list[dict[str, Any]] = []
        for idx, obs in enumerate(request.results() or ()):
            candidates = obs.topCandidates_(1)
            if not candidates:
                continue
            top = candidates[0]
            bbox = obs.boundingBox()
            observations.append(
                {
                    "index": idx,
                    "text": str(top.string()),
                    "confidence": float(top.confidence()),
                    "box": [
                        float(bbox.origin.x),
                        float(bbox.origin.y),
                        float(bbox.size.width),
                        float(bbox.size.height),
                    ],
                }
            )
        actual_rev = int(request.revision())

    return {
        "width": width,
        "height": height,
        "ocr_seconds": ocr_s,
        "revision": actual_rev,
        "observations": observations,
    }


def _child_watch(seconds: float, memory: int) -> None:
    from deepseek_vision.pdf import _peak_memory

    end = time.monotonic() + seconds
    while True:
        if _peak_memory() > memory:
            os._exit(_MEMORY_EXIT)
        if time.monotonic() > end:
            os._exit(_TIME_EXIT)
        time.sleep(0.02)


def _child_main(payload_json: str) -> None:
    req = json.loads(payload_json)
    op = req["op"]
    timeout_s = float(req.get("timeout_s", NORMAL_CHILD_TIMEOUT_S))
    memory_b = int(req.get("memory_b", MEMORY_LIMIT_BYTES))
    threading.Thread(target=_child_watch, args=(timeout_s, memory_b), daemon=True).start()

    try:
        if op == "import_only":
            t0 = time.perf_counter()
            import Foundation  # noqa: F401
            import objc  # noqa: F401
            import Vision  # noqa: F401

            ans: dict[str, Any] = {"ok": True, "import_s": time.perf_counter() - t0}

        elif op == "capabilities":
            import Vision

            req_obj = Vision.VNRecognizeTextRequest.alloc().init()
            req_obj.setRevision_(TARGET_REVISION)
            req_obj.setRecognitionLevel_(Vision.VNRequestTextRecognitionLevelAccurate)
            revs_set = Vision.VNRecognizeTextRequest.supportedRevisions()
            revs = [r for r in range(1, 20) if revs_set.containsIndex_(r)]
            langs, err = req_obj.supportedRecognitionLanguagesAndReturnError_(None)
            ans = {
                "ok": err is None,
                "current_revision": int(Vision.VNRecognizeTextRequest.currentRevision()),
                "default_revision": int(Vision.VNRecognizeTextRequest.defaultRevision()),
                "supported_revisions": revs,
                "supported_languages_rev3_accurate": [str(x) for x in (langs or ())],
                "error": str(err) if err is not None else None,
            }

        elif op == "render_and_ocr_single":
            t_imp0 = time.perf_counter()
            import Foundation  # noqa: F401
            import objc  # noqa: F401
            import Vision  # noqa: F401

            imp_s = time.perf_counter() - t_imp0
            from deepseek_vision.pdf import _page

            t_r0 = time.perf_counter()
            _, png_bytes = _page(Path(req["pdf"]), int(req["page"]), int(req["dpi"]))
            render_s = time.perf_counter() - t_r0
            res = _ocr_png_bytes(
                png_bytes,
                language_correction=bool(req.get("lc", False)),
                uses_cpu_only=bool(req.get("cpu_only", False)),
            )
            ans = {
                "ok": True,
                "import_s": imp_s,
                "render_s": render_s,
                "env_keys": sorted(os.environ.keys()),
                "api_key_present": "DEEPSEEK_API_KEY" in os.environ,
                **res,
            }

        elif op == "render_and_ocr_batch":
            from deepseek_vision.pdf import _page

            pages_out = []
            for item in req["items"]:
                t_r0 = time.perf_counter()
                _, png_bytes = _page(Path(item["pdf"]), int(item["page"]), int(req["dpi"]))
                render_s = time.perf_counter() - t_r0
                res = _ocr_png_bytes(png_bytes, language_correction=bool(req.get("lc", False)))
                pages_out.append({"key": item["key"], "render_s": render_s, **res})
            ans = {"ok": True, "pages": pages_out}

        elif op == "repeats":
            from deepseek_vision.pdf import _page

            repeats_n = int(req["repeats"])
            results = {}
            for item in req["items"]:
                _, png_bytes = _page(Path(item["pdf"]), int(item["page"]), int(req["dpi"]))
                # One warmup inside the process before measuring warm repeats.
                warmup = _ocr_png_bytes(png_bytes, language_correction=False)
                runs = []
                for _ in range(repeats_n):
                    r = _ocr_png_bytes(png_bytes, language_correction=False)
                    runs.append({"ocr_seconds": r["ocr_seconds"], "texts": [o["text"] for o in r["observations"]]})
                results[item["key"]] = {"warmup_ocr_s": warmup["ocr_seconds"], "runs": runs}
            ans = {"ok": True, "results": results}

        elif op == "ocr_raw_file":
            png_bytes = Path(req["path"]).read_bytes()
            res = _ocr_png_bytes(png_bytes, language_correction=False)
            ans = {"ok": True, **res}

        else:
            ans = {"ok": False, "error": f"Unknown op: {op}"}
    except Exception as exc:
        ans = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    sys.stdout.write(json.dumps(ans, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    os._exit(0)


# ---------------------------------------------------------------------------
# Parent-side metrics, comparison, and orchestration
# ---------------------------------------------------------------------------


def _parse_time_l(stderr: str) -> dict[str, Any]:
    def find_int(pat: str) -> int | None:
        m = re.search(pat, stderr)
        return int(m.group(1)) if m else None

    m_real = re.search(r"([0-9]+\.[0-9]+)\s+real", stderr)
    max_rss = find_int(r"(\d+)\s+maximum resident set size")
    peak_fp = find_int(r"(\d+)\s+peak memory footprint")
    return {
        "real_s": float(m_real.group(1)) if m_real else None,
        "max_rss_mb": round(max_rss / (1024 * 1024), 2) if max_rss is not None else None,
        "peak_footprint_mb": round(peak_fp / (1024 * 1024), 2) if peak_fp is not None else None,
    }


def _allowlisted_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: os.environ[k] for k in _ALLOWLIST_ENV if k in os.environ}
    if extra:
        env.update(extra)
    return env


def _spawn_child(
    req: dict[str, Any],
    *,
    env: dict[str, str] | None = None,
    measure_time_l: bool = True,
) -> dict[str, Any]:
    timeout_s = float(req.get("timeout_s", NORMAL_CHILD_TIMEOUT_S))
    cmd = [sys.executable, "-P", str(Path(__file__).resolve()), "--child", json.dumps(req)]
    if measure_time_l and Path("/usr/bin/time").exists():
        cmd = ["/usr/bin/time", "-l", *cmd]

    use_env = _allowlisted_env() if env is None else env
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            cmd,
            env=use_env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout_s + 5.0,
        )
        wall_s = time.perf_counter() - t0
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "rc": _TIME_EXIT,
            "wall_s": round(time.perf_counter() - t0, 4),
            "error": f"Parent timeout after {timeout_s + 5.0:.1f}s",
            "time_l": {},
        }

    time_l = _parse_time_l(proc.stderr) if measure_time_l else {}
    if proc.returncode == _TIME_EXIT:
        return {
            "ok": False,
            "rc": _TIME_EXIT,
            "wall_s": round(wall_s, 4),
            "error": f"Child hit _watch time limit ({timeout_s}s)",
            "time_l": time_l,
        }
    if proc.returncode == _MEMORY_EXIT:
        return {
            "ok": False,
            "rc": _MEMORY_EXIT,
            "wall_s": round(wall_s, 4),
            "error": "Child hit _watch memory limit",
            "time_l": time_l,
        }
    if proc.returncode != 0:
        return {
            "ok": False,
            "rc": proc.returncode,
            "wall_s": round(wall_s, 4),
            "error": f"Child exited with code {proc.returncode}: {proc.stderr[-300:].strip()}",
            "time_l": time_l,
        }
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    if not lines:
        return {
            "ok": False,
            "rc": proc.returncode,
            "wall_s": round(wall_s, 4),
            "error": "Empty child stdout",
            "time_l": time_l,
        }
    data = json.loads(lines[-1])
    data["rc"] = proc.returncode
    data["wall_s"] = round(wall_s, 4)
    data["time_l"] = time_l
    return data


def _cmd_out(cmd: list[str]) -> str | None:
    try:
        return subprocess.check_output(cmd, text=True, stderr=subprocess.DEVNULL).strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def _collect_environment(install_meta_path: Path | None) -> dict[str, Any]:
    pkgs = {}
    for name in (
        "pyobjc-core",
        "pyobjc-framework-Cocoa",
        "pyobjc-framework-CoreML",
        "pyobjc-framework-Quartz",
        "pyobjc-framework-Vision",
        "pypdfium2",
        "pillow",
    ):
        try:
            pkgs[name] = md.version(name)
        except md.PackageNotFoundError:
            pkgs[name] = None

    install_meta = None
    if install_meta_path and install_meta_path.exists():
        install_meta = json.loads(install_meta_path.read_text(encoding="utf-8"))

    mem_raw = _cmd_out(["sysctl", "-n", "hw.memsize"])
    return {
        "os_version": _cmd_out(["sw_vers", "-productVersion"]) or platform.mac_ver()[0],
        "os_build": _cmd_out(["sw_vers", "-buildVersion"]),
        "arch": platform.machine(),
        "cpu_brand": _cmd_out(["sysctl", "-n", "machdep.cpu.brand_string"]),
        "hw_model": _cmd_out(["sysctl", "-n", "hw.model"]),
        "ncpu": _cmd_out(["sysctl", "-n", "hw.ncpu"]),
        "mem_gb": round(int(mem_raw) / (1024**3), 1) if mem_raw and mem_raw.isdigit() else None,
        "hv_vmm_present": _cmd_out(["sysctl", "-n", "kern.hv_vmm_present"]),
        "python_version": platform.python_version(),
        "python_implementation": platform.python_implementation(),
        "packages": pkgs,
        "install": install_meta,
        "github_run_id": os.environ.get("GITHUB_RUN_ID"),
        "github_run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT"),
        "runner_name": os.environ.get("RUNNER_NAME"),
        "runner_os": os.environ.get("RUNNER_OS"),
        "runner_arch": os.environ.get("RUNNER_ARCH"),
        "image_os": os.environ.get("ImageOS"),
        "image_version": os.environ.get("ImageVersion"),
    }


def _levenshtein(a: str, b: str) -> int:
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    if len(a) < len(b):
        a, b = b, a
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, start=1):
        curr = [i]
        for j, cb in enumerate(b, start=1):
            cost = 0 if ca == cb else 1
            curr.append(min(prev[j] + 1, curr[j - 1] + 1, prev[j - 1] + cost))
        prev = curr
    return prev[-1]


def _norm_text(lines: list[str]) -> str:
    return re.sub(r"\s+", " ", " ".join(lines)).strip()


def _compute_cer(ref_lines: list[str], hyp_lines: list[str]) -> float:
    ref = _norm_text(ref_lines)
    hyp = _norm_text(hyp_lines)
    if not ref:
        return 0.0 if not hyp else 1.0
    return round(_levenshtein(ref, hyp) / len(ref), 5)


def _evaluate_numbers(expected_tokens: list[str], hyp_lines: list[str]) -> dict[str, Any]:
    text = _norm_text(hyp_lines)
    used = [False] * len(text)
    matched: list[str] = []
    missing_tokens: list[str] = []

    # Match longer tokens first so substrings like "1" do not steal digits from "$142,850.00".
    indexed = sorted(enumerate(expected_tokens), key=lambda pair: (-len(pair[1]), pair[0]))
    for _, tok in indexed:
        pat = re.compile(r"(?<![A-Za-z0-9])" + re.escape(tok) + r"(?![A-Za-z0-9])")
        found = False
        for m in pat.finditer(text):
            if not any(used[m.start() : m.end()]):
                for k in range(m.start(), m.end()):
                    used[k] = True
                matched.append(tok)
                found = True
                break
        if not found:
            missing_tokens.append(tok)

    # Extract remaining unmatched numeric-like tokens from OCR text.
    rem_chars = [ch if not used[i] else " " for i, ch in enumerate(text)]
    rem_text = "".join(rem_chars)
    extra_tokens = [m.group(0) for m in _NUM_TOKEN_RE.finditer(rem_text)]

    wrong = min(len(missing_tokens), len(extra_tokens))
    missing = max(0, len(missing_tokens) - len(extra_tokens))
    extra = max(0, len(extra_tokens) - len(missing_tokens))
    return {
        "expected": len(expected_tokens),
        "right": len(matched),
        "wrong": wrong,
        "missing": missing,
        "extra": extra,
        "missing_tokens": missing_tokens,
        "extra_tokens": extra_tokens,
    }


def _compare_baseline(base_obs: list[dict[str, Any]], obs: list[dict[str, Any]]) -> dict[str, Any]:
    base_texts = [o["text"] for o in base_obs]
    cur_texts = [o["text"] for o in obs]
    identical = base_texts == cur_texts
    diffs = []
    if not identical:
        max_len = max(len(base_texts), len(cur_texts))
        for i in range(max_len):
            bt = base_texts[i] if i < len(base_texts) else None
            ct = cur_texts[i] if i < len(cur_texts) else None
            if bt != ct:
                diffs.append({"index": i, "baseline": bt, "runner": ct})
    max_conf_delta = None
    max_box_delta = None
    if len(base_obs) == len(obs) and obs:
        max_conf_delta = round(
            max(abs(a["confidence"] - b["confidence"]) for a, b in zip(base_obs, obs, strict=True)), 5
        )
        max_box_delta = round(
            max(
                abs(av - bv)
                for a, b in zip(base_obs, obs, strict=True)
                for av, bv in zip(a["box"], b["box"], strict=True)
            ),
            5,
        )
    return {
        "identical_text": identical,
        "baseline_obs_count": len(base_obs),
        "runner_obs_count": len(obs),
        "diff_count": len(diffs),
        "diffs": diffs[:25],
        "max_conf_delta": max_conf_delta,
        "max_box_delta": max_box_delta,
    }


def _run_concurrent_first_starts(clear_pdf: Path) -> dict[str, Any]:
    """Measure two simultaneous cold starts in a separate CFFIXED_USER_HOME after normal cold start."""
    race_home = Path(tempfile.mkdtemp(prefix="dv-ocr-race-"))
    (race_home / "Library" / "Caches").mkdir(parents=True, exist_ok=True)
    try:
        env = _allowlisted_env({"HOME": str(race_home), "CFFIXED_USER_HOME": str(race_home), "TMPDIR": str(race_home)})
        req = {
            "op": "render_and_ocr_single",
            "pdf": str(clear_pdf),
            "page": 1,
            "dpi": OCR_DPI,
            "lc": False,
            "timeout_s": FIRST_OCR_TIMEOUT_S,
        }
        cmd = [sys.executable, "-P", str(Path(__file__).resolve()), "--child", json.dumps(req)]
        t0 = time.perf_counter()
        p1 = subprocess.Popen(
            cmd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )
        p2 = subprocess.Popen(
            cmd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )
        o1, e1 = p1.communicate(timeout=FIRST_OCR_TIMEOUT_S + 5.0)
        o2, e2 = p2.communicate(timeout=FIRST_OCR_TIMEOUT_S + 5.0)
        race_wall_s = round(time.perf_counter() - t0, 4)

        def parse_proc(rc: int, out: str, err: str) -> dict[str, Any]:
            lines = [line for line in out.splitlines() if line.strip()]
            if rc == 0 and lines:
                d = json.loads(lines[-1])
                return {
                    "ok": d.get("ok"),
                    "ocr_seconds": d.get("ocr_seconds"),
                    "obs_count": len(d.get("observations", [])),
                    "error": d.get("error"),
                }
            return {"ok": False, "rc": rc, "error": err[-300:].strip()}

        r1 = parse_proc(p1.returncode, o1, e1)
        r2 = parse_proc(p2.returncode, o2, e2)
        retry = None
        if not (r1.get("ok") and r2.get("ok")):
            retry_raw = _spawn_child(req, env=env, measure_time_l=False)
            retry = {
                "ok": retry_raw.get("ok"),
                "wall_s": retry_raw.get("wall_s"),
                "ocr_seconds": retry_raw.get("ocr_seconds"),
                "obs_count": len(retry_raw.get("observations", [])),
                "error": retry_raw.get("error"),
            }
        return {"race_wall_s": race_wall_s, "proc1": r1, "proc2": r2, "retry_after_race": retry}
    finally:
        shutil.rmtree(race_home, ignore_errors=True)


def _format_summary(report: dict[str, Any]) -> str:
    env = report["environment"]
    caps = report["capabilities"]
    first = report["first_ocr"]
    second = report["second_process_ocr"]
    rep = report["five_repeats"]
    race = report["concurrent_first_starts"]

    lines = [
        f"## Apple Vision OCR Feasibility — macOS {env['os_version']} ({env['os_build']}) / Python {env['python_version']}",
        "",
        f"- **Hardware / VM**: `{env['cpu_brand']}` | `{env['hw_model']}` | `{env['ncpu']}` vCPU | `{env['mem_gb']}` GB | `hv_vmm_present={env['hv_vmm_present']}` | `ImageOS={env['image_os']}` (`{env['image_version']}`)",
        f"- **PyObjC**: `Vision=={env['packages'].get('pyobjc-framework-Vision')}` | import `{report['import_time_s']}s` | rev3=`{TARGET_REVISION in caps.get('supported_revisions', [])}` | `en-US`=`{TARGET_LANGUAGE in caps.get('supported_languages_rev3_accurate', [])}`",
        f"- **First OCR (coldest in job)**: ok=`{first.get('ok')}` wall=`{first.get('wall_s')}s` ocr=`{round(first.get('ocr_seconds') or 0, 3)}s` RSS=`{first.get('time_l', {}).get('max_rss_mb')} MB` footprint=`{first.get('time_l', {}).get('peak_footprint_mb')} MB`",
        f"- **Second process OCR**: ok=`{second.get('ok')}` wall=`{second.get('wall_s')}s` ocr=`{round(second.get('ocr_seconds') or 0, 3)}s` RSS=`{second.get('time_l', {}).get('max_rss_mb')} MB`",
        f"- **5 repeats identical**: `{rep.get('all_identical')}` | warm median clear_scan=`{rep.get('pages', {}).get('clear_scan:p1', {}).get('median_s')}s` finance_table=`{rep.get('pages', {}).get('finance_table:p1', {}).get('median_s')}s`",
        f"- **Allowlist (no API key)**: `{report['allowlist_check'].get('passed')}` | **Corrupt image clean errors**: `{report['corrupt_image_check'].get('passed')}`",
        f"- **Concurrent cold starts (separate CFFIXED_USER_HOME)**: proc1=`{race['proc1'].get('ok')}` proc2=`{race['proc2'].get('ok')}` retry=`{(race.get('retry_after_race') or {}).get('ok')}`",
        "",
        "| Page | OCR s | Obs | CER | Numbers (right/wrong/miss) | Identical to macOS 27.3.1 |",
        "|---|---:|---:|---:|---|---|",
    ]
    for key, pg in report["fixtures"].items():
        nums = pg["numbers"]
        base = pg["vs_macos_27_3_1"]
        ident = "yes" if base["identical_text"] else f"no ({base['diff_count']} diffs)"
        lines.append(
            f"| `{key}` | {pg['ocr_seconds']:.3f} | {pg['obs_count']} | {pg['cer']:.4f} | "
            f"{nums['right']}/{nums['wrong']}/{nums['missing']} (of {nums['expected']}) | {ident} |"
        )
    if report["failures"]:
        lines.extend(["", "### Failures", *[f"- {msg}" for msg in report["failures"]]])
    else:
        lines.extend(["", "**Overall**: PASS"])
    lines.append("")
    lines.append(
        "_Memory values are `/usr/bin/time -l` for the Python child only; Vision may also work in macOS system processes not counted here._"
    )
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--child", help="Internal child payload JSON")
    parser.add_argument("--out-dir", type=Path, default=Path("ocr-feasibility-out"))
    parser.add_argument("--install-meta", type=Path, default=None)
    parser.add_argument("--summary-file", type=Path, default=None)
    args = parser.parse_args()

    if args.child is not None:
        _child_main(args.child)
        return 0

    args.out_dir.mkdir(parents=True, exist_ok=True)
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    baseline = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))

    failures: list[str] = []

    # 1. Environment (before touching Vision)
    env_info = _collect_environment(args.install_meta)

    # 2. Import time (import only, does not invoke Vision requests)
    imp_res = _spawn_child({"op": "import_only", "timeout_s": NORMAL_CHILD_TIMEOUT_S}, measure_time_l=False)
    import_time_s = round(float(imp_res["import_s"]), 4) if imp_res.get("ok") else None
    if not imp_res.get("ok"):
        failures.append(f"PyObjC import failed: {imp_res.get('error')}")

    # 3. FIRST OCR in the job before anything else touched Vision!
    clear_pdf = FIXTURES_DIR / "01_clear_scan.pdf"
    first_req = {
        "op": "render_and_ocr_single",
        "pdf": str(clear_pdf),
        "page": 1,
        "dpi": OCR_DPI,
        "lc": False,
        "timeout_s": FIRST_OCR_TIMEOUT_S,
    }
    first_ocr = _spawn_child(first_req, measure_time_l=True)
    first_diagnostics: dict[str, Any] = {}
    if not first_ocr.get("ok"):
        failures.append(f"First OCR failed: {first_ocr.get('error')}")
        # Minimal diagnostics if Vision fails/hangs: CPU-only test + explicit single retry (never hides failure)
        first_diagnostics["cpu_only"] = _spawn_child({**first_req, "cpu_only": True}, measure_time_l=True)
        first_diagnostics["retry"] = _spawn_child(first_req, measure_time_l=True)

    # 4. Vision capabilities (revision 3 and en-US)
    caps = _spawn_child({"op": "capabilities", "timeout_s": NORMAL_CHILD_TIMEOUT_S}, measure_time_l=False)
    if not caps.get("ok"):
        failures.append(f"Capabilities check failed: {caps.get('error')}")
    else:
        if TARGET_REVISION not in caps.get("supported_revisions", []):
            failures.append(
                f"VNRecognizeTextRequest revision {TARGET_REVISION} not supported: {caps.get('supported_revisions')}"
            )
        if TARGET_LANGUAGE not in caps.get("supported_languages_rev3_accurate", []):
            failures.append(f"{TARGET_LANGUAGE} not in supported accurate languages")

    # 5. Second-process OCR time (fresh child process after first OCR)
    second_ocr = _spawn_child({**first_req, "timeout_s": NORMAL_CHILD_TIMEOUT_S}, measure_time_l=True)
    if not second_ocr.get("ok"):
        failures.append(f"Second-process OCR failed: {second_ocr.get('error')}")

    # 6. Full fixture suite in ONE child process (200 DPI PDFium render + Vision OCR)
    batch_items = []
    truth_by_key: dict[str, dict[str, Any]] = {}
    fixture_rules: dict[str, dict[str, Any]] = {}
    for fx in manifest["fixtures"]:
        pdf_path = FIXTURES_DIR / fx["pdf"]
        for pg in fx["pages"]:
            key = pg["key"]
            batch_items.append({"key": key, "pdf": str(pdf_path), "page": pg["page"]})
            truth_by_key[key] = pg
            fixture_rules[key] = {"assert_amounts": fx["assert_amounts"], "is_blank": fx["is_blank"]}

    batch_res = _spawn_child(
        {"op": "render_and_ocr_batch", "items": batch_items, "dpi": OCR_DPI, "lc": False, "timeout_s": 60.0},
        measure_time_l=True,
    )
    fixtures_report: dict[str, Any] = {}
    if not batch_res.get("ok"):
        failures.append(f"Fixture batch OCR failed: {batch_res.get('error')}")
    else:
        for pg in batch_res["pages"]:
            key = pg["key"]
            obs = pg["observations"]
            obs_texts = [o["text"] for o in obs]
            truth = truth_by_key[key]
            cer = _compute_cer(truth["lines"], obs_texts)
            nums = _evaluate_numbers(truth["numeric_tokens"], obs_texts)
            base_obs = baseline["pages"][key]["observations"]
            vs_base = _compare_baseline(base_obs, obs)
            confs = [o["confidence"] for o in obs]

            fixtures_report[key] = {
                "width": pg["width"],
                "height": pg["height"],
                "render_s": round(pg["render_s"], 4),
                "ocr_seconds": round(pg["ocr_seconds"], 4),
                "obs_count": len(obs),
                "mean_confidence": round(statistics.mean(confs), 4) if confs else None,
                "min_confidence": round(min(confs), 4) if confs else None,
                "cer": cer,
                "numbers": nums,
                "vs_macos_27_3_1": vs_base,
                "observations": obs,
            }

            rules = fixture_rules[key]
            if rules["assert_amounts"]:
                num_errs = nums["wrong"] + nums["missing"]
                if num_errs > CLEAR_SCAN_MAX_NUMBER_ERRORS:
                    failures.append(f"{key} numbers wrong/missing: {nums}")
                if cer > CLEAR_SCAN_MAX_CER:
                    failures.append(f"{key} CER {cer} exceeds limit {CLEAR_SCAN_MAX_CER}")
            if rules["is_blank"] and len(obs) > BLANK_PAGE_MAX_OBS:
                failures.append(f"{key} blank page returned {len(obs)} observations")

    # 7. 5 repeats identical check (in one child process)
    repeat_items = [
        {"key": "clear_scan:p1", "pdf": str(FIXTURES_DIR / "01_clear_scan.pdf"), "page": 1},
        {"key": "finance_table:p1", "pdf": str(FIXTURES_DIR / "07_finance_table.pdf"), "page": 1},
    ]
    rep_raw = _spawn_child(
        {"op": "repeats", "items": repeat_items, "dpi": OCR_DPI, "repeats": 5, "timeout_s": 60.0},
        measure_time_l=True,
    )
    five_repeats: dict[str, Any] = {"ok": rep_raw.get("ok"), "time_l": rep_raw.get("time_l")}
    if not rep_raw.get("ok"):
        failures.append(f"5-repeat determinism run failed: {rep_raw.get('error')}")
    else:
        rep_pages = {}
        all_ident = True
        for key, data in rep_raw["results"].items():
            times = [r["ocr_seconds"] for r in data["runs"]]
            texts_list = [r["texts"] for r in data["runs"]]
            ident = all(t == texts_list[0] for t in texts_list[1:])
            all_ident = all_ident and ident
            rep_pages[key] = {
                "warmup_ocr_s": round(data["warmup_ocr_s"], 4),
                "identical_across_5": ident,
                "min_s": round(min(times), 4),
                "median_s": round(statistics.median(times), 4),
                "max_s": round(max(times), 4),
                "samples_s": [round(t, 4) for t in times],
            }
        five_repeats["all_identical"] = all_ident
        five_repeats["pages"] = rep_pages

    # 8. Allowlisted environment without DEEPSEEK_API_KEY
    os.environ["DEEPSEEK_API_KEY"] = "dummy-sentinel-do-not-pass-to-child"
    try:
        allow_env = _allowlisted_env()
        assert "DEEPSEEK_API_KEY" not in allow_env
        allow_res = _spawn_child(
            {**first_req, "timeout_s": NORMAL_CHILD_TIMEOUT_S}, env=allow_env, measure_time_l=False
        )
    finally:
        os.environ.pop("DEEPSEEK_API_KEY", None)
    allow_passed = bool(allow_res.get("ok") and not allow_res.get("api_key_present"))
    allowlist_check = {
        "passed": allow_passed,
        "ok": allow_res.get("ok"),
        "api_key_present_in_child": allow_res.get("api_key_present"),
        "child_env_keys": allow_res.get("env_keys"),
        "ocr_seconds": round(allow_res["ocr_seconds"], 4) if allow_res.get("ocr_seconds") is not None else None,
        "error": allow_res.get("error"),
    }
    if not allow_passed:
        failures.append(f"Allowlisted env check failed: {allowlist_check}")

    # 9. Corrupt images produce clean errors (no crash/hang)
    corrupt_tmp = Path(tempfile.mkdtemp(prefix="dv-ocr-corrupt-"))
    try:
        garbage_path = corrupt_tmp / "garbage.png"
        garbage_path.write_bytes(b"not a valid png at all")
        from deepseek_vision.pdf import _page

        _, valid_png = _page(clear_pdf, 1, OCR_DPI)
        trunc_path = corrupt_tmp / "truncated.png"
        trunc_path.write_bytes(valid_png[:120])

        c_garb = _spawn_child(
            {"op": "ocr_raw_file", "path": str(garbage_path), "timeout_s": NORMAL_CHILD_TIMEOUT_S}, measure_time_l=False
        )
        c_trunc = _spawn_child(
            {"op": "ocr_raw_file", "path": str(trunc_path), "timeout_s": NORMAL_CHILD_TIMEOUT_S}, measure_time_l=False
        )
    finally:
        shutil.rmtree(corrupt_tmp, ignore_errors=True)

    corrupt_passed = (
        c_garb.get("rc") == 0
        and c_garb.get("ok") is False
        and bool(c_garb.get("error"))
        and c_trunc.get("rc") == 0
        and c_trunc.get("ok") is False
        and bool(c_trunc.get("error"))
    )
    corrupt_check = {"passed": corrupt_passed, "garbage": c_garb, "truncated_png": c_trunc}
    if not corrupt_passed:
        failures.append(f"Corrupt image clean-error check failed: {corrupt_check}")

    # 10. Two simultaneous first starts in separate CFFIXED_USER_HOME (after normal cold start)
    concurrent = _run_concurrent_first_starts(clear_pdf)

    report = {
        "schema_version": 1,
        "limits": {
            "first_ocr_timeout_s": FIRST_OCR_TIMEOUT_S,
            "normal_child_timeout_s": NORMAL_CHILD_TIMEOUT_S,
            "memory_limit_bytes": MEMORY_LIMIT_BYTES,
            "clear_scan_max_cer": CLEAR_SCAN_MAX_CER,
            "clear_scan_max_number_errors": CLEAR_SCAN_MAX_NUMBER_ERRORS,
            "blank_page_max_obs": BLANK_PAGE_MAX_OBS,
        },
        "environment": env_info,
        "import_time_s": import_time_s,
        "first_ocr": first_ocr,
        "first_ocr_diagnostics": first_diagnostics,
        "capabilities": caps,
        "second_process_ocr": second_ocr,
        "batch_time_l": batch_res.get("time_l"),
        "batch_wall_s": batch_res.get("wall_s"),
        "fixtures": fixtures_report,
        "five_repeats": five_repeats,
        "allowlist_check": allowlist_check,
        "corrupt_image_check": corrupt_check,
        "concurrent_first_starts": concurrent,
        "failures": failures,
        "passed": len(failures) == 0,
    }

    json_path = args.out_dir / "result.json"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    summary_md = _format_summary(report)
    (args.out_dir / "summary.md").write_text(summary_md, encoding="utf-8")
    if args.summary_file is not None:
        with args.summary_file.open("a", encoding="utf-8") as handle:
            handle.write(summary_md)

    print(summary_md)
    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
