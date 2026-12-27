// Sine session worker for DoPEBridge (partial class continuation).
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Text;
using System.Threading;
using Doli.DoPE10;

static partial class BridgeHost {
    class SineJob {
        public double MeanN, AmplitudeN, FrequencyHz, RampNps, DestinationN, GuardN, GuardSmm, GuardDeltaMm, HoldSeconds;
        public double ProtectPosUpperMm, ProtectPosLowerMm, ProtectLoadUpperN, ProtectLoadLowerN;
        public int Cycles;
        public string PeakCtrl = "ONE";
        public string SessionId, SessionDir;
    }
    static int sineCallSeq = 0;
    static readonly string SinePhaseHeader = "sample_seq,segment,host_utc,host_local,host_elapsed_s,api_time_s,F_N,S_mm,Cycles,CtrlState1,CtrlState2,SafetyState,InSignals,OutSignals,ActiveCtrl,UpperLimits,LowerLimits,UpperSft,LowerSft,BitOut0,Command,Feedback,Output,state_text";
    static readonly string SineHoldHeader = "sample_seq,host_utc,host_local,host_elapsed_s,api_time_s,F_N,S_mm,Cycles,CtrlState1,CtrlState2,SafetyState,InSignals,OutSignals,ActiveCtrl,UpperLimits,LowerLimits,UpperSft,LowerSft,BitOut0,Command,Feedback,Output,state_text";

    static int SineCall(StreamWriter calls, string name, string args, Func<int> fn) {
        Stopwatch sw = Stopwatch.StartNew(); int rc = -999999; string err = null;
        try { rc = fn(); } catch (Exception ex) { err = ex.GetType().FullName + ": " + ex.Message; }
        sw.Stop(); long seq = ++sineCallSeq;
        var r = new Dictionary<string, object> { { "seq", seq }, { "ts_local", Iso(DateTime.Now) }, { "name", name }, { "args", args }, { "rc", rc }, { "rc_name", err == null ? ErrName(rc) : "EXCEPTION" }, { "elapsed_ms", sw.ElapsedMilliseconds } };
        if (err != null) r["exception"] = err;
        try { if (calls != null) { calls.WriteLine(MiniJson.Serialize(r)); calls.Flush(); } } catch { }
        if (err != null || rc != 0) Log("SINE CALL " + name + " -> " + rc + " " + (err ?? ErrName(rc)));
        return rc;
    }
    static void SineEvent(StreamWriter ev, string kind, Dictionary<string, object> data) {
        try {
            if (data == null) data = new Dictionary<string, object>();
            data["event"] = kind; data["ts_local"] = Iso(DateTime.Now);
            if (ev != null) { ev.WriteLine(MiniJson.Serialize(data)); ev.Flush(); }
            Log("SINE EVENT " + kind + " " + MiniJson.Serialize(data));
        } catch { }
    }
    static void WriteSineRow(StreamWriter w, long seq, string segment, DoPE.Data d, double elapsed) {
        DateTime now = DateTime.Now; double f = d.Sensor[1], s = d.Sensor[0] * 1000.0;
        w.WriteLine(string.Join(",", new string[] {
            seq.ToString(), segment, now.ToUniversalTime().ToString("o", Inv), Iso(now), elapsed.ToString("F6", Inv), d.Time.ToString("R", Inv),
            f.ToString("R", Inv), s.ToString("R", Inv), d.Cycles.ToString(), U16(d.CtrlState1).ToString(), U16(d.CtrlState2).ToString(), U16(d.SafetyState).ToString(),
            U16(d.InSignals).ToString(), U16(d.OutSignals).ToString(), Convert.ToInt32(d.ActiveCtrl).ToString(),
            U16(d.UpperLimits).ToString(), U16(d.LowerLimits).ToString(), U16(d.UpperSft).ToString(), U16(d.LowerSft).ToString(),
            ((d.BitOut != null && d.BitOut.Length > 0) ? U16(d.BitOut[0]).ToString() : "0"),
            d.Command.ToString("R", Inv), d.Feedback.ToString("R", Inv), d.Output.ToString("R", Inv), "\"" + StateText(d) + "\""
        }));
    }
    static void WriteHoldRow(StreamWriter w, long seq, DoPE.Data d, double elapsed) {
        DateTime now = DateTime.Now; double f = d.Sensor[1], s = d.Sensor[0] * 1000.0;
        w.WriteLine(string.Join(",", new string[] {
            seq.ToString(), now.ToUniversalTime().ToString("o", Inv), Iso(now), elapsed.ToString("F6", Inv), d.Time.ToString("R", Inv),
            f.ToString("R", Inv), s.ToString("R", Inv), d.Cycles.ToString(), U16(d.CtrlState1).ToString(), U16(d.CtrlState2).ToString(), U16(d.SafetyState).ToString(),
            U16(d.InSignals).ToString(), U16(d.OutSignals).ToString(), Convert.ToInt32(d.ActiveCtrl).ToString(),
            U16(d.UpperLimits).ToString(), U16(d.LowerLimits).ToString(), U16(d.UpperSft).ToString(), U16(d.LowerSft).ToString(),
            ((d.BitOut != null && d.BitOut.Length > 0) ? U16(d.BitOut[0]).ToString() : "0"),
            d.Command.ToString("R", Inv), d.Feedback.ToString("R", Inv), d.Output.ToString("R", Inv), "\"" + StateText(d) + "\""
        }));
    }

    static Dictionary<string, object> CmdStartSine(Dictionary<string, object> req) {
        RequireMotion(); RequireIdle();
        double mean = DArg(req, "mean_n", double.NaN), amp = DArg(req, "amplitude_n", double.NaN), freq = DArg(req, "frequency_hz", double.NaN);
        if (double.IsNaN(mean) || double.IsNaN(amp) || double.IsNaN(freq)) throw new BridgeError("BAD_REQUEST", "mean_n, amplitude_n, frequency_hz are required");
        if (!req.ContainsKey("cycles")) throw new BridgeError("BAD_REQUEST", "cycles is required");
        int cycles = IArg(req, "cycles", 0);
        string peak = SArg(req, "peak_ctrl", "ONE").ToUpperInvariant();
        if (peak != "ONE" && peak != "NONE") throw new BridgeError("BAD_REQUEST", "peak_ctrl must be ONE or NONE");
        double ramp = DArg(req, "ramp_nps", 100.0), dest = DArg(req, "destination_n", 0.0), hold = DArg(req, "hold_seconds", 0.0);
        double guardS = DArg(req, "guard_s_mm", 5.0), guardDelta = DArg(req, "guard_delta_mm", 3.0);
        double guardN = DArg(req, "guard_n", Math.Max(Math.Abs(mean) + 2.2 * amp + 100.0, 3200.0));
        if (amp <= 0) throw new BridgeError("BAD_REQUEST", "amplitude_n must be > 0");
        if (freq <= 0 || freq > 5.0) throw new BridgeError("BAD_REQUEST", "frequency_hz must be in (0,5] (100 Hz data logging)");
        if (cycles < 1 || cycles > 2000) throw new BridgeError("BAD_REQUEST", "cycles must be in [1,2000]");
        if (ramp <= 0 || ramp > 500.0) throw new BridgeError("BAD_REQUEST", "ramp_nps must be in (0,500]");
        if (hold < 0 || hold > 3600) throw new BridgeError("BAD_REQUEST", "hold_seconds must be in [0,3600]");
        if (guardS <= 0 || guardDelta <= 0) throw new BridgeError("BAD_REQUEST", "guard_s_mm and guard_delta_mm must be > 0");
        if (guardN <= Math.Abs(mean) + amp + 20.0) throw new BridgeError("BAD_REQUEST", "guard_n must exceed |mean|+amplitude+20 N");
        if (guardN > 60000.0) throw new BridgeError("BAD_REQUEST", "guard_n must be <= 60000 N");
        if (Math.Abs(mean) + amp > 50000.0) throw new BridgeError("BAD_REQUEST", "|mean|+amplitude must be <= 50000 N (sensor nominal range)");

        DoPE.Data d = ReadCurrent("before start_sine");
        if (!DriveOn(d)) throw new BridgeError("PRECONDITION", "Drive must be ON before start_sine");
        if (!HighPressure(d)) throw new BridgeError("PRECONDITION", "HIGH pressure must be selected before start_sine");
        if (Convert.ToInt32(d.ActiveCtrl) != 2) throw new BridgeError("PRECONDITION", "ActiveCtrl must be LOAD (2); call move_zero target=load first. Current=" + ActiveCtrlName(Convert.ToInt32(d.ActiveCtrl)));
        if (Math.Abs(d.Sensor[1]) > 20.0) throw new BridgeError("PRECONDITION", "Load must be near 0 N before start_sine: F_N=" + d.Sensor[1].ToString("F3", Inv));
        DoPE.CtrlParameter pp = new DoPE.CtrlParameter(), pl = new DoPE.CtrlParameter();
        int rp = Call("Ctrl.RdCtrlParameter", "POS pre-sine", () => (int)e.Ctrl.RdCtrlParameter(DoPE.CTRL.POS, ref pp));
        int rl = Call("Ctrl.RdCtrlParameter", "LOAD pre-sine", () => (int)e.Ctrl.RdCtrlParameter(DoPE.CTRL.LOAD, ref pl));
        if (rp != 0 || rl != 0) throw new BridgeError("DOPE_ERROR", "Could not read protect limits before start_sine");
        if ((int)pp.SoftEndReaktion != (int)DoPE.REACT.ACTION || (int)pl.SoftEndReaktion != (int)DoPE.REACT.ACTION) throw new BridgeError("PRECONDITION", "Protect limits must be active (REACT.ACTION) before start_sine");
        ValidateWorkingLimits(d, pp.UpperSoftEnd, pp.LowerSoftEnd, pl.UpperSoftEnd, pl.LowerSoftEnd);
        double highNeed = Math.Max(0.0, mean + amp), lowNeed = Math.Min(0.0, mean - amp);
        if (pl.UpperSoftEnd <= highNeed + 20.0) throw new BridgeError("PRECONDITION", "LOAD upper protect limit " + pl.UpperSoftEnd.ToString("F1", Inv) + " N does not safely cover waveform peak " + (mean + amp).ToString("F1", Inv) + " N + 20 N margin (requires > " + (highNeed + 20.0).ToString("F1", Inv) + " N)");
        if (pl.LowerSoftEnd >= lowNeed - 10.0) throw new BridgeError("PRECONDITION", "LOAD lower protect limit " + pl.LowerSoftEnd.ToString("F1", Inv) + " N does not safely cover waveform minimum / zero return " + Math.Min(0.0, mean - amp).ToString("F1", Inv) + " N - 10 N margin (requires < " + (lowNeed - 10.0).ToString("F1", Inv) + " N)");
        if (dest < pl.LowerSoftEnd + 5.0 || dest > pl.UpperSoftEnd - 5.0) throw new BridgeError("PRECONDITION", "destination_n is outside protect limits");

        string ts = DateTime.Now.ToString("yyyyMMdd_HHmmss", Inv);
        string sid = "sine_" + ts; string sdir = Path.Combine(outRoot, sid); int suffix = 1;
        while (Directory.Exists(sdir)) { sid = "sine_" + ts + "_" + suffix; sdir = Path.Combine(outRoot, sid); suffix++; }
        Directory.CreateDirectory(sdir);
        cachedLimits = new Dictionary<string, object> {
            { "pos", new Dictionary<string, object> { { "upper_m", pp.UpperSoftEnd }, { "lower_m", pp.LowerSoftEnd }, { "upper_mm", pp.UpperSoftEnd * 1000.0 }, { "lower_mm", pp.LowerSoftEnd * 1000.0 }, { "reaction", (int)pp.SoftEndReaktion }, { "reaction_name", Enum.GetName(typeof(DoPE.REACT), (int)pp.SoftEndReaktion) } } },
            { "load", new Dictionary<string, object> { { "upper_n", pl.UpperSoftEnd }, { "lower_n", pl.LowerSoftEnd }, { "reaction", (int)pl.SoftEndReaktion }, { "reaction_name", Enum.GetName(typeof(DoPE.REACT), (int)pl.SoftEndReaktion) } } }
        };
        cachedTare = ReadTare();
        DrainData(300);
        var job = new SineJob { MeanN = mean, AmplitudeN = amp, FrequencyHz = freq, Cycles = cycles, PeakCtrl = peak, RampNps = ramp, DestinationN = dest, GuardN = guardN, GuardSmm = guardS, GuardDeltaMm = guardDelta, HoldSeconds = hold, SessionId = sid, SessionDir = sdir,
            ProtectPosUpperMm = pp.UpperSoftEnd * 1000.0, ProtectPosLowerMm = pp.LowerSoftEnd * 1000.0, ProtectLoadUpperN = pl.UpperSoftEnd, ProtectLoadLowerN = pl.LowerSoftEnd };
        lock (sineLock) {
            sineSessionId = sid; sineSessionDir = sdir; sineTargetCycles = cycles; sineCyclesObserved = 0; sineGuard = null; sineError = null;
            sineFmin = double.NaN; sineFmax = double.NaN; shF = d.Sensor[1]; shS = d.Sensor[0] * 1000.0; shCycles = d.Cycles; shApiTime = d.Time;
            shC1 = U16(d.CtrlState1); shC2 = U16(d.CtrlState2); shSaf = U16(d.SafetyState); shIn = U16(d.InSignals); shOut = U16(d.OutSignals); shActive = Convert.ToInt32(d.ActiveCtrl);
            shCmd = d.Command; shFb = d.Feedback; shOutp = d.Output; shBitOut0 = (d.BitOut != null && d.BitOut.Length > 0) ? U16(d.BitOut[0]) : 0; shStateText = StateText(d);
            lastSineSummary = null;
        }
        sineStopRequested = false; sineShutdownRequested = false;
        sineState = "sine_running"; sineStartUtc = DateTime.UtcNow; sineActive = true;
        try {
            sineThread = new Thread(() => SineWorker(job)); sineThread.IsBackground = true; sineThread.Name = "sine-" + sid; sineThread.Start();
        } catch (Exception ex) {
            sineActive = false; sineState = "error"; sineError = "thread start failed: " + ex.Message;
            throw new BridgeError("INTERNAL", sineError);
        }
        return new Dictionary<string, object> {
            { "session_id", sid }, { "session_dir", sdir }, { "state", "sine_running" },
            { "params", new Dictionary<string, object> { { "mean_n", mean }, { "amplitude_n", amp }, { "frequency_hz", freq }, { "cycles", cycles }, { "peak_ctrl", peak }, { "ramp_nps", ramp }, { "destination_n", dest }, { "hold_seconds", hold }, { "guard_n", guardN }, { "guard_s_mm", guardS }, { "guard_delta_mm", guardDelta } } }
        };
    }

    static void SineWorker(SineJob job) {
        StreamWriter phase = null, calls = null, events = null, hold = null;
        long seq = 0, holdSeq = 0; int sampleCount = 0; bool filesOpen = false; bool normalEnd = false, userStopped = false, shutdownFlag = false, guardFlag = false;
        string finalState = "error"; string finalError = null; string guardText = null;
        Stopwatch sw = Stopwatch.StartNew();
        var meta = new Dictionary<string, object>();
        int cycBefore = 0, cycAfter = 0;
        try {
            phase = new StreamWriter(Path.Combine(job.SessionDir, "sine_phase_samples.csv"), false, new UTF8Encoding(false)); phase.AutoFlush = true; phase.WriteLine(SinePhaseHeader);
            calls = new StreamWriter(Path.Combine(job.SessionDir, "sine_calls.jsonl"), false, new UTF8Encoding(false)); calls.AutoFlush = true;
            events = new StreamWriter(Path.Combine(job.SessionDir, "sine_events.jsonl"), false, new UTF8Encoding(false)); events.AutoFlush = true;
            filesOpen = true;
            DoPE.Data pre = ReadCurrent("sine pre");
            cycBefore = pre.Cycles; double preF = pre.Sensor[1], preS = pre.Sensor[0] * 1000.0;
            meta["experiment"] = "LF5504 DoPEBridge sine session"; meta["session_id"] = job.SessionId; meta["started_local"] = Iso(DateTime.Now);
            meta["sine_mean_N"] = job.MeanN; meta["sine_amplitude_N"] = job.AmplitudeN; meta["sine_frequency_Hz"] = job.FrequencyHz; meta["sine_cycles_requested"] = job.Cycles;
            meta["sine_peakctrl"] = job.PeakCtrl; meta["sine_ramp_Nps"] = job.RampNps; meta["sine_destination_N"] = job.DestinationN; meta["sine_guard_N"] = job.GuardN;
            meta["sine_hold_seconds"] = job.HoldSeconds; meta["sine_pre_F_N"] = preF; meta["sine_pre_S_mm"] = preS; meta["cycles_before"] = cycBefore;
        meta["protect_limits"] = cachedLimits; meta["tare_before"] = cachedTare;
        meta["protect_pos_upper_mm"] = job.ProtectPosUpperMm; meta["protect_pos_lower_mm"] = job.ProtectPosLowerMm;
        meta["protect_load_upper_N"] = job.ProtectLoadUpperN; meta["protect_load_lower_N"] = job.ProtectLoadLowerN;
            meta["sine_R_ratio"] = Math.Abs(job.AmplitudeN) > 0 ? (job.MeanN - job.AmplitudeN) / (job.MeanN + job.AmplitudeN) : 0.0;
            SineEvent(events, "sine_start", new Dictionary<string, object> { { "mean_n", job.MeanN }, { "amplitude_n", job.AmplitudeN }, { "frequency_hz", job.FrequencyHz }, { "cycles", job.Cycles }, { "peak_ctrl", job.PeakCtrl }, { "ramp_nps", job.RampNps }, { "guard_n", job.GuardN } });

            short tan = -1;
            string args = "WaveForm=SINE; MoveCtrl=LOAD; PeakCtrl=" + job.PeakCtrl + "; RelativeDestination=false; SpeedToStart=" + job.RampNps.ToString("R", Inv) + " N/s; Offset=" + job.MeanN.ToString("R", Inv) + " N; Amplitude=" + job.AmplitudeN.ToString("R", Inv) + " N; HaltAtPlusAmplitude=0; HaltAtMinusAmplitude=0; Frequency=" + job.FrequencyHz.ToString("R", Inv) + " Hz; HalfCycles=" + (job.Cycles * 2) + "; SpeedToDestination=" + job.RampNps.ToString("R", Inv) + " N/s; Destination=" + job.DestinationN.ToString("R", Inv) + " N; sweeps OFF; superposition OFF; bimodal CTRL_OFF";
            int rc = SineCall(calls, "Move.DynCycles", args, () => (int)e.Move.DynCycles(DoPE.DYN_WAVEFORM.SINE, false, job.PeakCtrl == "ONE" ? DoPE.DYN_PEAKCTRL.ONE : DoPE.DYN_PEAKCTRL.NONE, DoPE.CTRL.LOAD, false, job.RampNps, job.MeanN, job.AmplitudeN, 0.0, 0.0, job.FrequencyHz, job.Cycles * 2, job.RampNps, job.DestinationN, DoPE.DYN_SWEEP.OFF, 0.0, 0.0, 0, DoPE.DYN_SWEEP.OFF, 0.0, 0.0, 0, DoPE.DYN_SWEEP.OFF, 0.0, 0.0, 0, DoPE.DYN_SUPERPOS.OFF, 0.0, 0.0, DoPE.DYN_BIMODAL.CTRL_OFF, DoPE.SENSOR.SENSOR_F, 0.0, 0.0, 1.0, ref tan));
            meta["sine_rc"] = rc; meta["sine_tan"] = tan;
            if (rc != 0) {
                finalError = "Move.DynCycles failed: " + ErrName(rc); meta["sine_rc"] = rc; meta["sine_tan"] = tan;
                SineEvent(events, "dyncycles_failed", new Dictionary<string, object> { { "rc", rc }, { "rc_name", ErrName(rc) }, { "tan", tan } });
                try { StopMotionInternal(); SafeShutdownInternal(); WaitAfterOnOff(); } catch { }
                finalState = "error"; normalEnd = false;
            } else {
                double expectedCycleS = (double)job.Cycles / job.FrequencyHz;
                double rampS = (Math.Abs(job.MeanN) + job.AmplitudeN) / job.RampNps;
                double activeTimeout = 10.0 + 2.0 * rampS + 10.0;
                double maxSineS = expectedCycleS + 2.0 * rampS + 60.0;
                bool sawActive = false, done = false; double activeFirst = double.NaN, activeLast = double.NaN; int cycMax = cycBefore; string guard = null; long other = 0;
                while (true) {
                    if (sineStopRequested) { SineEvent(events, "stop_requested", new Dictionary<string, object> { { "phase", "05_sine" } }); break; }
                    if (sineShutdownRequested) { SineEvent(events, "shutdown_requested", new Dictionary<string, object> { { "phase", "05_sine" } }); break; }
                    bool got = false;
                    for (int drain = 0; drain < 150; drain++) {
                        if (sineStopRequested || sineShutdownRequested) break;
                        DoPE.Data d = new DoPE.Data(); int grc = (int)e.Data.GetData(ref d);
                        if (grc == 0) {
                            got = true; seq++; sampleCount++;
                            double f = d.Sensor[1], smm = d.Sensor[0] * 1000.0;
                            WriteSineRow(phase, seq, "05_sine", d, sw.Elapsed.TotalSeconds);
                            UpdateShared(d);
                            int c1 = U16(d.CtrlState1), c2 = U16(d.CtrlState2), saf = U16(d.SafetyState), ii = U16(d.InSignals);
                            if (d.Cycles > cycMax) cycMax = d.Cycles;
                            bool active = (c2 & (int)DoPE.CTRL2.CYCLES_ACTIVE) != 0;
                            if (active) { if (!sawActive) activeFirst = d.Time; sawActive = true; activeLast = d.Time; }
                            double activeDur = sawActive ? (d.Time - activeFirst) : 0.0;
                            if (sawActive && !active && (activeDur >= expectedCycleS * 0.9 || (cycMax - cycBefore) >= job.Cycles)) { done = true; break; }
                            if (Math.Abs(f) > job.GuardN) { guard = "F_guard F_N=" + f.ToString("F2", Inv) + " > " + job.GuardN.ToString("F1", Inv); break; }
                            if (Math.Abs(smm) > job.GuardSmm) { guard = "S_abs_guard S_mm=" + smm.ToString("F3", Inv) + " > " + job.GuardSmm.ToString("F1", Inv); break; }
                            if (Math.Abs(smm - preS) > job.GuardDeltaMm) { guard = "S_delta_guard dS_mm=" + (smm - preS).ToString("F3", Inv) + " > " + job.GuardDeltaMm.ToString("F1", Inv); break; }
                            if ((c2 & (int)DoPE.CTRL2.ERROR) != 0 || (c2 & (int)DoPE.CTRL2.HIGH_PRESSURE) == 0 || saf != 0 || d.ModuleError != 0 || U16(d.UpperLimits) != 0 || U16(d.LowerLimits) != 0 || ii != 0) { guard = "state_guard c1=0x" + c1.ToString("X4") + " c2=0x" + c2.ToString("X4") + " saf=0x" + saf.ToString("X4") + " in=0x" + ii.ToString("X4") + " mod=" + d.ModuleError; break; }
                        } else if (grc == 32769) break; else { other++; break; }
                    }
                    PollEvents();
                    if (done || guard != null) break;
                    if (sineStopRequested || sineShutdownRequested) break;
                    double el = sw.Elapsed.TotalSeconds;
                    if (!sawActive && el > activeTimeout) { guard = "CYCLES_ACTIVE not observed within " + activeTimeout.ToString("F1", Inv) + "s"; break; }
                    if (el > maxSineS) { guard = "sine_duration_guard exceeded " + maxSineS.ToString("F1", Inv) + "s"; break; }
                    if (!got) Thread.Sleep(1);
                    if (other > 50) { guard = "repeated GetData errors"; break; }
                }
                cycAfter = cycMax;
                lock (sineLock) { sineCyclesObserved = Math.Max(0, cycMax - cycBefore); }
                if (sineStopRequested) {
                    userStopped = true; finalState = "stopped_holding";
                    SineEvent(events, "stopping_for_user", new Dictionary<string, object> { { "phase", "05_sine" }, { "cycles_observed", cycMax - cycBefore } });
                    StopMotionInternal(); WaitAfterOnOff();
                    finalState = "stopped_holding";
                } else if (sineShutdownRequested) {
                    shutdownFlag = true; finalState = "shutdown";
                    SineEvent(events, "shutdown_for_user", new Dictionary<string, object> { { "phase", "05_sine" } });
                    StopMotionInternal(); SafeShutdownInternal(); WaitAfterOnOff();
                } else if (guard != null) {
                    guardFlag = true; guardText = guard; finalState = "guard_aborted";
                    SineEvent(events, "guard", new Dictionary<string, object> { { "guard", guard }, { "cycles_observed", cycMax - cycBefore } });
                    StopMotionInternal(); SafeShutdownInternal(); WaitAfterOnOff();
                    finalState = "guard_aborted";
                } else if (done) {
                    SineEvent(events, "cycles_done", new Dictionary<string, object> { { "cycles_observed", cycMax - cycBefore }, { "active_first_s", activeFirst }, { "active_last_s", activeLast } });
                    // Wait for return-to-zero; keep logging 06_after_sine_return.
                    double returnStart = sw.Elapsed.TotalSeconds, returnMax = 2.5 + rampS + 20.0;
                    bool nearZero = false; int stable = 0; bool moved = false; double lastF = double.NaN, lastS = double.NaN;
                    while (true) {
                        if (sineStopRequested || sineShutdownRequested) break;
                        bool got = false;
                        for (int drain = 0; drain < 150; drain++) {
                            if (sineStopRequested || sineShutdownRequested) break;
                            DoPE.Data d = new DoPE.Data(); int grc = (int)e.Data.GetData(ref d);
                            if (grc == 0) { got = true; seq++; sampleCount++; WriteSineRow(phase, seq, moved ? "07_after_sine_to_zero" : "06_after_sine_return", d, sw.Elapsed.TotalSeconds); UpdateShared(d); lastF = d.Sensor[1]; lastS = d.Sensor[0] * 1000.0; }
                            else if (grc == 32769) break; else break;
                        }
                        PollEvents();
                        double el = sw.Elapsed.TotalSeconds - returnStart;
                        if (el >= 2.5) {
                            DoPE.Data dcur;
                            if (TryReadCurrent(out dcur)) { lastF = dcur.Sensor[1]; lastS = dcur.Sensor[0] * 1000.0; if (Math.Abs(lastF) <= 20.0) stable++; else stable = 0; if (stable >= 2) { nearZero = true; break; } }
                        }
                        if (el > returnMax) break;
                        if (!got) Thread.Sleep(1);
                    }
                    if (!nearZero && !sineStopRequested && !sineShutdownRequested) {
                        DoPE.Data dcur; bool needMove = !TryReadCurrent(out dcur) || Math.Abs(dcur.Sensor[1]) > 20.0;
                        if (needMove) {
                            short tanZ = -1;
                            SineCall(calls, "Move.Pos", "CTRL.LOAD post-sine return speed=" + job.RampNps.ToString("R", Inv) + " N/s dest=0.0 N", () => (int)e.Move.Pos(DoPE.CTRL.LOAD, job.RampNps, 0.0, ref tanZ));
                            moved = true; double moveStart = sw.Elapsed.TotalSeconds;
                            while (sw.Elapsed.TotalSeconds - moveStart < rampS + 25.0) {
                                if (sineStopRequested || sineShutdownRequested) break;
                                bool got = false;
                                for (int drain = 0; drain < 150; drain++) {
                                    if (sineStopRequested || sineShutdownRequested) break;
                                    DoPE.Data dd = new DoPE.Data(); int grc = (int)e.Data.GetData(ref dd);
                                    if (grc == 0) { got = true; seq++; sampleCount++; WriteSineRow(phase, seq, "07_after_sine_to_zero", dd, sw.Elapsed.TotalSeconds); UpdateShared(dd); lastF = dd.Sensor[1]; lastS = dd.Sensor[0] * 1000.0; }
                                    else if (grc == 32769) break; else break;
                                }
                                PollEvents();
                                if (!double.IsNaN(lastF) && Math.Abs(lastF) <= 20.0) { nearZero = true; break; }
                                if (!got) Thread.Sleep(1);
                            }
                        }
                    }
                    if (sineStopRequested) {
                        userStopped = true; finalState = "stopped_holding"; StopMotionInternal(); WaitAfterOnOff();
                    } else if (sineShutdownRequested) {
                        shutdownFlag = true; finalState = "shutdown"; StopMotionInternal(); SafeShutdownInternal(); WaitAfterOnOff();
                    } else if (!nearZero) {
                        finalError = "Post-sine load not near zero: F_N=" + (double.IsNaN(lastF) ? double.NaN : lastF).ToString("F2", Inv);
                        finalState = "error"; SineEvent(events, "post_sine_zero_failed", new Dictionary<string, object> { { "error", finalError }, { "F_N", lastF }, { "S_mm", lastS } });
                        StopMotionInternal(); SafeShutdownInternal(); WaitAfterOnOff();
                    } else {
                        finalState = "sine_complete"; normalEnd = true;
                        SineEvent(events, "returned_to_zero", new Dictionary<string, object> { { "F_N", lastF }, { "S_mm", lastS } });
                        if (job.HoldSeconds > 0) {
                            hold = new StreamWriter(Path.Combine(job.SessionDir, "sine_hold_samples.csv"), false, new UTF8Encoding(false)); hold.AutoFlush = true; hold.WriteLine(SineHoldHeader);
                            lock (sineLock) { sineState = "sine_holding"; }
                            Stopwatch hsw = Stopwatch.StartNew(); long otherHold = 0;
                            while (hsw.Elapsed.TotalSeconds < job.HoldSeconds) {
                                if (sineStopRequested || sineShutdownRequested) break;
                                bool got = false;
                                for (int drain = 0; drain < 150; drain++) {
                                    if (sineStopRequested || sineShutdownRequested) break;
                                    DoPE.Data d = new DoPE.Data(); int grc = (int)e.Data.GetData(ref d);
                                    if (grc == 0) { got = true; holdSeq++; sampleCount++; WriteHoldRow(hold, holdSeq, d, hsw.Elapsed.TotalSeconds); UpdateShared(d); }
                                    else if (grc == 32769) break; else { otherHold++; break; }
                                }
                                PollEvents();
                                if (!got) Thread.Sleep(1);
                                if (otherHold > 50) break;
                            }
                            SineEvent(events, "hold_end", new Dictionary<string, object> { { "hold_samples", holdSeq }, { "stop_requested", sineStopRequested }, { "shutdown_requested", sineShutdownRequested } });
                        }
                        SafeShutdownInternal(); WaitAfterOnOff();
                        if (sineShutdownRequested) { shutdownFlag = true; finalState = "shutdown"; } else { finalState = "sine_complete"; }
                    }
                } else {
                    finalError = "Sine loop exited without done/guard/stop"; finalState = "error";
                    try { StopMotionInternal(); SafeShutdownInternal(); WaitAfterOnOff(); } catch { }
                }
            }
        } catch (Exception ex) {
            finalError = ex.GetType().FullName + ": " + ex.Message; finalState = "error";
            Log("SINE WORKER EXCEPTION: " + ex);
            try { SineEvent(events, "exception", new Dictionary<string, object> { { "error", finalError } }); } catch { }
            try { if (connected && e != null) { StopMotionInternal(); SafeShutdownInternal(); WaitAfterOnOff(); } } catch { }
        } finally {
            try {
                meta["sine_done"] = normalEnd; meta["sine_guard"] = guardText; meta["sine_stopped_by_user"] = userStopped; meta["sine_shutdown"] = shutdownFlag;
                meta["sine_error"] = finalError; meta["sine_state"] = finalState; meta["sine_wall_s"] = sw.Elapsed.TotalSeconds; meta["sine_samples"] = sampleCount; meta["hold_samples"] = holdSeq;
                meta["cycles_after"] = cycAfter; meta["cycles_delta"] = Math.Max(0, cycAfter - cycBefore);
                double fmin, fmax; lock (sineLock) { fmin = sineFmin; fmax = sineFmax; }
                meta["sine_F_min_N"] = double.IsNaN(fmin) ? null : (object)fmin; meta["sine_F_max_N"] = double.IsNaN(fmax) ? null : (object)fmax;
                meta["finished_local"] = Iso(DateTime.Now);
                try { File.WriteAllText(Path.Combine(job.SessionDir, "sine_meta.json"), MiniJson.Serialize(meta), new UTF8Encoding(false)); } catch { }
            } catch { }
            try { if (phase != null) { phase.Flush(); phase.Dispose(); } } catch { }
            try { if (hold != null) { hold.Flush(); hold.Dispose(); } } catch { }
            try { if (calls != null) { calls.Flush(); calls.Dispose(); } } catch { }
            try { if (events != null) { events.Flush(); events.Dispose(); } } catch { }
            lock (sineLock) {
                if (double.IsNaN(sineFmin)) sineFmin = shF; if (double.IsNaN(sineFmax)) sineFmax = shF;
                if (shF < sineFmin) sineFmin = shF; if (shF > sineFmax) sineFmax = shF;
                sineState = finalState; sineGuard = guardText; sineError = finalError; sineCyclesObserved = Math.Max(0, cycAfter - cycBefore);
            }
            sineActive = false;
            try {
                Dictionary<string, object> summ = SineSummary();
                if (summ != null) { summ["session_id"] = job.SessionId; summ["session_dir"] = job.SessionDir; summ["state"] = finalState; summ["active"] = false; summ["target_cycles"] = job.Cycles; summ["cycles_observed"] = Math.Max(0, cycAfter - cycBefore); summ["guard"] = guardText; summ["error"] = finalError; summ["files"] = new Dictionary<string, object> { { "phase_csv", Path.Combine(job.SessionDir, "sine_phase_samples.csv") }, { "hold_csv", File.Exists(Path.Combine(job.SessionDir, "sine_hold_samples.csv")) ? Path.Combine(job.SessionDir, "sine_hold_samples.csv") : null }, { "meta_json", Path.Combine(job.SessionDir, "sine_meta.json") } }; lastSineSummary = summ; }
            } catch { }
            Log("SINE END state=" + finalState + " done=" + normalEnd + " guard=" + guardText + " cycles=" + (cycAfter - cycBefore) + " wall=" + sw.Elapsed.TotalSeconds.ToString("F2", Inv));
        }
    }
}
