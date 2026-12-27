#!/usr/bin/env python
"""Analyze a SineForceProbe session: measured force waveform, command tracking, cycles, peaks/valleys, plots.

Usage: python analyze_sine.py <session_dir> [--out <output_dir>]
"""
import csv
import json
import math
import os
import sys

import numpy as np
from PIL import Image, ImageDraw, ImageFont


def load_font(size, bold=False):
    names = ["arialbd.ttf" if bold else "arial.ttf", "segoeui.ttf"]
    for n in names:
        p = os.path.join(r"C:\Windows\Fonts", n)
        if os.path.exists(p):
            try:
                return ImageFont.truetype(p, size)
            except Exception:
                pass
    return ImageFont.load_default()


F_TITLE = load_font(34, True)
F_LABEL = load_font(22)
F_TICK = load_font(17)
F_LEGEND = load_font(19)


def fmt(v, digits=2):
    if v is None:
        return "-"
    if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
        return "-"
    return f"{v:.{digits}f}"


def draw_plot(out_path, title, xlabel, ylabel, series, xlabel_fmt=None, ylabel_fmt=None, integer_x=False):
    """series: list of dicts {x, y, color, label, width, marker(bool)}."""
    W, H = 1600, 900
    ml, mr, mt, mb = 115, 70, 95, 95
    img = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(img)
    d.text((ml, 28), title, fill="#111111", font=F_TITLE)

    xs = np.concatenate([np.asarray(s["x"], dtype=float) for s in series if len(s["x"])])
    ys = np.concatenate([np.asarray(s["y"], dtype=float) for s in series if len(s["y"])])
    xmin, xmax = float(np.nanmin(xs)), float(np.nanmax(xs))
    ymin, ymax = float(np.nanmin(ys)), float(np.nanmax(ys))
    if xmax <= xmin:
        xmax = xmin + 1.0
    if ymax <= ymin:
        ymax = ymin + 1.0
    xp = (xmax - xmin) * 0.04
    yp = (ymax - ymin) * 0.08
    xmin -= xp
    xmax += xp
    ymin -= yp
    ymax += yp

    def px(x):
        return ml + (float(x) - xmin) / (xmax - xmin) * (W - ml - mr)

    def py(y):
        return H - mb - (float(y) - ymin) / (ymax - ymin) * (H - mt - mb)

    # grid and ticks
    if integer_x:
        step = max(1, int(math.ceil((xmax - xmin) / 10.0)))
        xticks = [v for v in range(int(math.ceil(xmin)), int(math.floor(xmax)) + 1, step)]
        if not xticks:
            xticks = [xmin, xmax]
    else:
        xticks = [xmin + (xmax - xmin) * i / 5 for i in range(6)]
    for xv in xticks:
        gx = px(xv)
        d.line([(gx, mt), (gx, H - mb)], fill="#e6e6e6", width=1)
        txt = (xlabel_fmt or (lambda v: f"{v:.1f}"))(xv)
        d.text((gx - d.textlength(txt, font=F_TICK) / 2, H - mb + 10), txt, fill="#333333", font=F_TICK)
    for i in range(6):
        yv = ymin + (ymax - ymin) * i / 5
        gy = py(yv)
        d.line([(ml, gy), (W - mr, gy)], fill="#e6e6e6", width=1)
        txt = (ylabel_fmt or (lambda v: f"{v:.1f}"))(yv)
        d.text((ml - 12 - d.textlength(txt, font=F_TICK), gy - 10), txt, fill="#333333", font=F_TICK)
    d.rectangle([ml, mt, W - mr, H - mb], outline="#222222", width=2)
    d.text((W // 2 - 60, H - 48), xlabel, fill="#111111", font=F_LABEL)
    d.text((15, mt + 50), ylabel, fill="#111111", font=F_LABEL)

    for s in series:
        sx = np.asarray(s["x"], dtype=float)
        sy = np.asarray(s["y"], dtype=float)
        if len(sx) == 0:
            continue
        color = s.get("color", "#1f77b4")
        width = int(s.get("width", 2))
        pts = [(px(a), py(b)) for a, b in zip(sx, sy) if np.isfinite(a) and np.isfinite(b)]
        if s.get("marker"):
            r = 5
            for (a, b) in pts:
                d.ellipse([a - r, b - r, a + r, b + r], fill=color, outline="white")
        elif len(pts) >= 2:
            d.line(pts, fill=color, width=width, joint="curve")
        elif len(pts) == 1:
            a, b = pts[0]
            d.ellipse([a - 4, b - 4, a + 4, b + 4], fill=color)

    # legend
    lx, ly = W - mr - 300, mt + 12
    for s in series:
        lab = s.get("label", "")
        if not lab:
            continue
        d.rectangle([lx, ly + 6, lx + 26, ly + 16], fill=s.get("color", "#1f77b4"))
        d.text((lx + 34, ly), lab, fill="#111111", font=F_LEGEND)
        ly += 28
    img.save(out_path)
    return out_path


def sine_fit(t, y, freq):
    w = 2 * math.pi * freq
    X = np.column_stack([np.ones_like(t), np.sin(w * t), np.cos(w * t)])
    coef, *_ = np.linalg.lstsq(X, y, rcond=None)
    mean = float(coef[0])
    amp = float(math.hypot(coef[1], coef[2]))
    phase = float(math.atan2(coef[2], coef[1]))  # y = mean + amp*sin(w*t + phase)
    resid = y - X @ coef
    return {"mean": mean, "amplitude": amp, "phase_rad": phase, "rms_residual": float(np.sqrt(np.mean(resid ** 2)))}


def main():
    args = [a for a in sys.argv[1:]]
    if not args:
        print("Usage: python analyze_sine.py <session_dir> [--out <output_dir>]")
        return 2
    session = args[0]
    outdir = session
    if "--out" in args:
        outdir = args[args.index("--out") + 1]
    os.makedirs(outdir, exist_ok=True)
    meta_path = os.path.join(session, "sine_meta.json")
    meta = {}
    if os.path.exists(meta_path):
        with open(meta_path, encoding="utf-8") as f:
            meta = json.load(f)
    csv_path = os.path.join(session, "sine_phase_samples.csv")
    if not os.path.exists(csv_path):
        print("missing", csv_path)
        return 1
    with open(csv_path, encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    sin_rows = [r for r in rows if r.get("segment") == "05_sine"]
    if len(sin_rows) < 10:
        print("NO SINUSOIDAL SEGMENT: 05_sine rows =", len(sin_rows))
        return 0

    def arr(name, cast=float):
        return np.array([cast(r[name]) for r in sin_rows])

    t = arr("api_time_s")
    F = arr("F_N")
    S = arr("S_mm")
    cmd = arr("Command")
    fb = arr("Feedback")
    out = arr("Output")
    c2 = arr("CtrlState2", int)
    cyc = arr("Cycles", int)
    active = (c2 & 0x400) != 0
    if active.sum() < 20:
        print("NO ACTIVE CYCLES (CtrlState2 CYCLES_ACTIVE bit 0x400 not observed); active rows =", int(active.sum()))
        return 0
    ia = np.where(active)[0]
    i0, i1 = int(ia[0]), int(ia[-1])
    # active window may contain tiny gaps; use contiguous active mask arrays (all rows between first/last active)
    tA, FA, SA, cmdA, fbA, outA, c2A, cycA = (t[i0:i1 + 1], F[i0:i1 + 1], S[i0:i1 + 1], cmd[i0:i1 + 1],
                                              fb[i0:i1 + 1], out[i0:i1 + 1], c2[i0:i1 + 1], cyc[i0:i1 + 1])
    n = len(tA)
    freq = float(meta.get("sine_frequency_Hz", 1.0))
    if freq <= 0:
        freq = 1.0
    # fit central 80% to avoid start/end partial cycles or ramps
    a, b = int(n * 0.12), max(int(n * 0.88), int(n * 0.12) + 10)
    fitFb = sine_fit(tA[a:b], fbA[a:b], freq)
    fitCmd = sine_fit(tA[a:b], cmdA[a:b], freq)

    # full segment (including start/stop ramp) stats
    all_stats = {
        "rows": len(sin_rows),
        "t_first_s": float(t[0]), "t_last_s": float(t[-1]),
        "F_min_N": float(np.min(F)), "F_max_N": float(np.max(F)), "F_mean_N": float(np.mean(F)),
        "Command_min_N": float(np.min(cmd)), "Command_max_N": float(np.max(cmd)),
        "S_min_mm": float(np.min(S)), "S_max_mm": float(np.max(S)),
        "Cycles_first": int(cyc[0]), "Cycles_last": int(cyc[-1]),
    }
    active_stats = {
        "rows": int(n),
        "t_first_s": float(tA[0]), "t_last_s": float(tA[-1]), "duration_s": float(tA[-1] - tA[0]),
        "F_min_N": float(np.min(FA)), "F_max_N": float(np.max(FA)), "F_mean_N": float(np.mean(FA)),
        "Command_min_N": float(np.min(cmdA)), "Command_max_N": float(np.max(cmdA)),
        "S_min_mm": float(np.min(SA)), "S_max_mm": float(np.max(SA)), "S_mean_mm": float(np.mean(SA)),
        "Output_min_pct": float(np.min(outA)), "Output_max_pct": float(np.max(outA)),
        "Cycles_first": int(cycA[0]), "Cycles_last": int(cycA[-1]),
    }

    # per-cycle peak/valley from fitted phase (measured feedback)
    period = 1.0 / freq
    phase = fitFb["phase_rad"]
    # y = mean + A*sin(w*t + phase); peak at w*t+phase = pi/2 + 2*pi*k
    t_peak_base = (math.pi / 2 - phase) / (2 * math.pi * freq)
    k0 = int(math.floor((tA[0] - t_peak_base) / period)) - 1
    k1 = int(math.ceil((tA[-1] - t_peak_base) / period)) + 1
    peaks = []
    for k in range(k0, k1 + 1):
        tp = t_peak_base + k * period
        lo, hi = tp - period / 2.0, tp + period / 2.0
        mask = (tA >= lo) & (tA <= hi)
        if mask.sum() < 10:
            continue
        span = float(tA[mask][-1] - tA[mask][0])
        if span < 0.85 * period:
            continue
        fmax = float(np.max(FA[mask]))
        fmin = float(np.min(FA[mask]))
        fmean = float(np.mean(FA[mask]))
        peaks.append({"cycle": len(peaks) + 1, "t_peak_s": tp, "peak_N": fmax, "valley_N": fmin,
                      "mean_N": fmean, "amplitude_N": (fmax - fmin) / 2.0})
    peaks_arr = np.array([p["peak_N"] for p in peaks], dtype=float)
    valleys_arr = np.array([p["valley_N"] for p in peaks], dtype=float)
    means_arr = np.array([p["mean_N"] for p in peaks], dtype=float)
    pv_stats = None
    if len(peaks) > 0:
        pv_stats = {
            "cycles_detected": len(peaks),
            "peak_mean_N": float(np.mean(peaks_arr)), "peak_min_N": float(np.min(peaks_arr)), "peak_max_N": float(np.max(peaks_arr)),
            "valley_mean_N": float(np.mean(valleys_arr)), "valley_min_N": float(np.min(valleys_arr)), "valley_max_N": float(np.max(valleys_arr)),
            "mean_of_peak_valley_N": float(np.mean(means_arr)),
            "amplitude_from_peaks_N": float(np.mean((peaks_arr - valleys_arr) / 2.0)),
        }

    summary = {
        "session": os.path.abspath(session),
        "plan": {
            "mean_N": meta.get("sine_mean_N"), "amplitude_N": meta.get("sine_amplitude_N"),
            "frequency_Hz": meta.get("sine_frequency_Hz"), "cycles_requested": meta.get("sine_cycles_requested"),
            "peakctrl": meta.get("sine_peakctrl"), "ramp_Nps": meta.get("sine_ramp_Nps"),
            "guard_N": meta.get("sine_guard_N"),
            "protect_pos_upper_mm": meta.get("protect_pos_upper_mm"), "protect_pos_lower_mm": meta.get("protect_pos_lower_mm"),
            "protect_load_upper_N": meta.get("protect_load_upper_N"), "protect_load_lower_N": meta.get("protect_load_lower_N"),
        },
        "meta_sine": {
            "sine_done": meta.get("sine_done"), "sine_guard": meta.get("sine_guard"),
            "cycles_before": meta.get("cycles_before"), "cycles_after": meta.get("cycles_after"),
            "cycles_delta": meta.get("cycles_delta"), "sine_wall_s": meta.get("sine_wall_s"),
            "sine_call_rc": meta.get("sine_rc"), "sine_tan": meta.get("sine_tan"),
        },
        "all_segment": all_stats,
        "active_cycles_segment": active_stats,
        "fit_feedback": fitFb,
        "fit_command": fitCmd,
        "peak_valley": pv_stats,
    }
    with open(os.path.join(outdir, "sine_analysis.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    if peaks:
        with open(os.path.join(outdir, "sine_cycle_peaks.csv"), "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=["cycle", "t_peak_s", "peak_N", "valley_N", "mean_N", "amplitude_N"])
            w.writeheader()
            for p in peaks:
                w.writerow(p)

    # ---- plots ----
    t_rel = t - t[0]
    draw_plot(os.path.join(outdir, "sine_waveform_force_time.png"),
              "Sine Force Test - Force vs Time (full 05_sine segment)",
              "Time from start of 05_sine [s]", "Force [N]",
              [{"x": t_rel, "y": fb, "color": "#1f77b4", "label": "Feedback (measured F)", "width": 2},
               {"x": t_rel, "y": cmd, "color": "#ff7f0e", "label": "Command", "width": 1}])
    draw_plot(os.path.join(outdir, "sine_waveform_force_time_zoom.png"),
              "Sine Force Test - Force vs Time (first 5 cycles, zoom)",
              "Time from first active cycle [s]", "Force [N]",
              [{"x": tA[:min(n, int(5.5 / freq * 100))] - tA[0], "y": fbA[:min(n, int(5.5 / freq * 100))], "color": "#1f77b4", "label": "Feedback (measured F)", "width": 2},
               {"x": tA[:min(n, int(5.5 / freq * 100))] - tA[0], "y": cmdA[:min(n, int(5.5 / freq * 100))], "color": "#ff7f0e", "label": "Command", "width": 1}])
    draw_plot(os.path.join(outdir, "sine_position_time.png"),
              "Sine Force Test - Position vs Time (full 05_sine segment)",
              "Time from start of 05_sine [s]", "Position S [mm]",
              [{"x": t_rel, "y": S, "color": "#2ca02c", "label": "S (displacement)", "width": 2}])
    if peaks:
        cyc_idx = [p["cycle"] for p in peaks]
        draw_plot(os.path.join(outdir, "sine_peak_valley_vs_cycle.png"),
                  "Sine Force Test - Peak / Valley vs Cycle",
                  "Cycle index", "Force [N]",
                  [{"x": cyc_idx, "y": [p["peak_N"] for p in peaks], "color": "#d62728", "label": "Peak F", "marker": True},
                   {"x": cyc_idx, "y": [p["valley_N"] for p in peaks], "color": "#9467bd", "label": "Valley F", "marker": True},
                   {"x": cyc_idx, "y": [p["mean_N"] for p in peaks], "color": "#7f7f7f", "label": "Cycle mean", "width": 2}],
                  xlabel_fmt=lambda v: f"{v:.0f}", ylabel_fmt=lambda v: f"{v:.0f}", integer_x=True)
    draw_plot(os.path.join(outdir, "sine_hysteresis_force_position.png"),
              "Sine Force Test - Force vs Position (active cycles)",
              "Position S [mm]", "Force F [N]",
              [{"x": SA, "y": FA, "color": "#1f77b4", "label": "Measured F-S", "width": 1}],
              xlabel_fmt=lambda v: f"{v:.3f}", ylabel_fmt=lambda v: f"{v:.0f}")

    # ---- Markdown summary ----
    def g(d, k, dg=2):
        return fmt(d.get(k) if isinstance(d, dict) else None, dg)

    md = []
    md.append("# 正弦载荷试验分析摘要\n")
    md.append(f"- 会话：`{os.path.abspath(session)}`\n")
    md.append(f"- 方案：均值 {fmt(meta.get('sine_mean_N'),1)} N，振幅 ±{fmt(meta.get('sine_amplitude_N'),1)} N，频率 {fmt(meta.get('sine_frequency_Hz'),2)} Hz，周期数 {meta.get('sine_cycles_requested')}，PeakCtrl={meta.get('sine_peakctrl')}\n")
    md.append(f"- DynCycles：rc={meta.get('sine_rc')}，TAN={meta.get('sine_tan')}，完成={meta.get('sine_done')}，guard={meta.get('sine_guard')}\n")
    md.append(f"- 周期计数：{meta.get('cycles_before')} → {meta.get('cycles_after')}（Δ={meta.get('cycles_delta')}）\n\n")
    md.append("## 实测统计\n")
    md.append(f"- 完整 05_sine 段：F {fmt(all_stats['F_min_N'])} … {fmt(all_stats['F_max_N'])} N；Command {fmt(all_stats['Command_min_N'])} … {fmt(all_stats['Command_max_N'])} N；S {fmt(all_stats['S_min_mm'],3)} … {fmt(all_stats['S_max_mm'],3)} mm\n")
    md.append(f"- CYCLES_ACTIVE 段：{active_stats['duration_s']:.2f} s，{active_stats['rows']} 样本；F {fmt(active_stats['F_min_N'])} … {fmt(active_stats['F_max_N'])} N（均值 {fmt(active_stats['F_mean_N'])} N）；S {fmt(active_stats['S_min_mm'],3)} … {fmt(active_stats['S_max_mm'],3)} mm\n")
    md.append(f"- 正弦拟合（Feedback，中央 80%）：均值 {fitFb['mean']:.2f} N，幅值 {fitFb['amplitude']:.2f} N，RMS 残差 {fitFb['rms_residual']:.2f} N\n")
    md.append(f"- 正弦拟合（Command）：均值 {fitCmd['mean']:.2f} N，幅值 {fitCmd['amplitude']:.2f} N，RMS 残差 {fitCmd['rms_residual']:.2f} N\n")
    if pv_stats:
        md.append(f"- 逐周期峰/谷：检测到 {pv_stats['cycles_detected']} 个周期；峰均值 {fmt(pv_stats['peak_mean_N'])} N（{fmt(pv_stats['peak_min_N'])}…{fmt(pv_stats['peak_max_N'])}），谷均值 {fmt(pv_stats['valley_mean_N'])} N（{fmt(pv_stats['valley_min_N'])}…{fmt(pv_stats['valley_max_N'])}），提取幅值 {fmt(pv_stats['amplitude_from_peaks_N'])} N，平均 {(pv_stats['peak_mean_N']+pv_stats['valley_mean_N'])/2:.2f} N\n")
    md.append("\n## 图与数据文件\n")
    md.append("- `sine_waveform_force_time.png`：力-时间（全程）\n- `sine_waveform_force_time_zoom.png`：力-时间（前 5 个周期放大）\n- `sine_position_time.png`：位移-时间\n- `sine_peak_valley_vs_cycle.png`：峰/谷值-周期\n- `sine_hysteresis_force_position.png`：力-位移曲线\n- `sine_cycle_peaks.csv` / `sine_analysis.json`\n")
    md.append("\n> 注：以上为 DoPE 100 Hz 原始数据后处理结果；峰/谷值由拟合相位划分周期后取 F 的 max/min。原始软件显示的峰谷曲线可能需要原厂 DynamicExpert 的数据存储/绘图模块另行导出。\n")
    with open(os.path.join(outdir, "sine_analysis.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(md))

    print("ANALYSIS DONE ->", outdir)
    print(json.dumps({k: summary[k] for k in ["plan", "meta_sine", "fit_feedback", "fit_command", "peak_valley"]}, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
