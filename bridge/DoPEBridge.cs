// LF5504 MCP bridge (v0.1)
// Persistent DoPE session + newline-delimited JSON command protocol.
// Build: see build.ps1 (x86, .NET Framework 4.x, references DoPE10Net.dll + System.Web.Extensions.dll).
// stdout is protocol-only; diagnostics go to stderr / bridge_log.txt.
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;
using Doli.DoPE10;

class BridgeOptions {
    public string OutDir = "";
    public string DopeDir = "";
    public bool AllowMotion = false;
    public double Rate = 0.01;
    public static BridgeOptions Parse(string[] args) {
        BridgeOptions o = new BridgeOptions();
        for (int i = 0; i < args.Length; i++) {
            string a = args[i];
            if (a == "--out" && i + 1 < args.Length) o.OutDir = args[++i];
            else if (a == "--dope-dir" && i + 1 < args.Length) o.DopeDir = args[++i];
            else if (a == "--allow-motion") o.AllowMotion = true;
            else if (a == "--rate" && i + 1 < args.Length) o.Rate = double.Parse(args[++i], CultureInfo.InvariantCulture);
            else if (a == "--help" || a == "-h") { Console.Error.WriteLine("DoPEBridge --out <dir> [--dope-dir <dir>] [--allow-motion] [--rate 0.01]"); Environment.Exit(0); }
            else throw new ArgumentException("Unknown argument: " + a);
        }
        if (string.IsNullOrEmpty(o.OutDir)) throw new ArgumentException("--out is required");
        if (o.Rate <= 0 || o.Rate > 1.0) throw new ArgumentException("--rate must be in (0,1] seconds");
        return o;
    }
}

class Program {
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern bool SetDllDirectory(string lpPathName);
    static string dopeDir;
    static Assembly ResolveAssembly(object sender, ResolveEventArgs args) {
        try {
            string name = new AssemblyName(args.Name).Name;
            if (name != "DoPE10Net" && name != "netstandard" && name != "Newtonsoft.Json") return null;
            string dir = dopeDir;
            if (string.IsNullOrEmpty(dir)) dir = AppDomain.CurrentDomain.BaseDirectory;
            string p = Path.Combine(dir, name + ".dll");
            if (File.Exists(p)) return Assembly.LoadFrom(p);
            return null;
        } catch { return null; }
    }
    static int Main(string[] args) {
        BridgeOptions opt;
        try { opt = BridgeOptions.Parse(args); }
        catch (Exception ex) {
            try {
                var w = new StreamWriter(Console.OpenStandardOutput(), new UTF8Encoding(false)); w.AutoFlush = true;
                w.WriteLine(MiniJson.Serialize(new Dictionary<string, object> { { "event", "startup_error" }, { "message", ex.Message } }));
            } catch { }
            Console.Error.WriteLine("ARGS ERROR: " + ex.Message);
            return 2;
        }
        try {
            dopeDir = string.IsNullOrEmpty(opt.DopeDir) ? AppDomain.CurrentDomain.BaseDirectory : opt.DopeDir;
            if (!string.IsNullOrEmpty(dopeDir)) SetDllDirectory(dopeDir);
            AppDomain.CurrentDomain.AssemblyResolve += ResolveAssembly;
            // Invoke via reflection so BridgeHost / DoPE10Net are loaded only AFTER the resolver is registered.
            Type bh = typeof(Program).Assembly.GetType("BridgeHost", true);
            MethodInfo mi = bh.GetMethod("Run", BindingFlags.Public | BindingFlags.Static);
            object res = mi.Invoke(null, new object[] { opt });
            return Convert.ToInt32(res, CultureInfo.InvariantCulture);
        } catch (Exception ex) {
            Exception root = ex; while (root.InnerException != null) root = root.InnerException;
            try {
                var w = new StreamWriter(Console.OpenStandardOutput(), new UTF8Encoding(false)); w.AutoFlush = true;
                w.WriteLine(MiniJson.Serialize(new Dictionary<string, object> { { "event", "startup_error" }, { "message", root.GetType().Name + ": " + root.Message } }));
            } catch { }
            Console.Error.WriteLine("FATAL: " + root);
            return 1;
        }
    }
}

class BridgeError : Exception {
    public string Code;
    public BridgeError(string code, string message) : base(message) { Code = code; }
}

static partial class BridgeHost {
    [DllImport("DoPE10.dll", CallingConvention = CallingConvention.StdCall)]
    static extern int DoPEDefineNIC(int port, byte[] mac);
    static readonly CultureInfo Inv = CultureInfo.InvariantCulture;
    static JavaScriptSerializer jss = new JavaScriptSerializer();
    static string outRoot, dopeDir;
    static bool allowMotion = false;
    static double rate = 0.01;
    static Edc e;
    static bool connected = false;
    static StreamWriter proto, logW, bridgeEvents, bridgeCalls;
    static StreamWriter stdinReader;
    static StreamReader stdin;
    static readonly object protoLock = new object();
    static readonly object logLock = new object();
    static readonly object callLock = new object();
    static readonly object qLock = new object();
    static Queue<string> cmdQueue = new Queue<string>();
    static AutoResetEvent qEvent = new AutoResetEvent(false);
    static long callSeq = 0;
    static volatile bool exiting = false;
    static volatile bool sineActive = false;
    static volatile bool sineStopRequested = false;
    static volatile bool sineShutdownRequested = false;
    static volatile string sineState = "idle";
    static Thread sineThread = null;
    static readonly object sineLock = new object();
    static string sineSessionId = null, sineSessionDir = null, sineGuard = null, sineError = null;
    static int sineTargetCycles = 0, sineCyclesObserved = 0;
    static int shC1 = 0, shC2 = 0, shSaf = 0, shIn = 0, shOut = 0, shActive = 0, shCycles = 0, shBitOut0 = 0;
    static double shF = double.NaN, shS = double.NaN, shApiTime = double.NaN, shCmd = double.NaN, shFb = double.NaN, shOutp = double.NaN;
    static double sineFmin = double.NaN, sineFmax = double.NaN;
    static string shStateText = "";
    static DateTime sineStartUtc = DateTime.MinValue;
    static Dictionary<string, object> cachedLimits = null, cachedTare = null, lastSineSummary = null;
    const string EOF = "__LF5504_BRIDGE_EOF__";

    static string Iso(DateTime d) { return d.ToString("yyyy-MM-ddTHH:mm:ss.fffK", Inv); }
    static int U16(short s) { return (int)(ushort)s; }
    static string ErrName(int rc) { try { return Enum.GetName(typeof(DoPE.ERR), rc) ?? ("rc_" + rc); } catch { return "rc_" + rc; } }
    static List<string> FlagNames(Type t, int v) {
        var l = new List<string>();
        foreach (object o in Enum.GetValues(t)) { long n = Convert.ToInt64(o); if (n <= 0 || n > int.MaxValue) continue; if ((v & (int)n) == (int)n) l.Add(Enum.GetName(t, o)); }
        return l;
    }
    static string JoinBits(List<string> l) { return l.Count == 0 ? "0" : string.Join("|", l.ToArray()); }
    static string StateText(DoPE.Data d) {
        int c1 = U16(d.CtrlState1), c2 = U16(d.CtrlState2), saf = U16(d.SafetyState), ins = U16(d.InSignals), outs = U16(d.OutSignals);
        return "CTRL1=0x" + c1.ToString("X4") + "(" + JoinBits(FlagNames(typeof(DoPE.CTRL1), c1)) + ");CTRL2=0x" + c2.ToString("X4") + "(" + JoinBits(FlagNames(typeof(DoPE.CTRL2), c2)) + ");SAF=0x" + saf.ToString("X4") + "(" + JoinBits(FlagNames(typeof(DoPE.SAFST), saf)) + ");IN=0x" + ins.ToString("X4") + "(" + JoinBits(FlagNames(typeof(DoPE.IN_SIG), ins)) + ");OUT=0x" + outs.ToString("X4") + "(" + JoinBits(FlagNames(typeof(DoPE.O_SIG), outs)) + ")";
    }
    static string ActiveCtrlName(int v) {
        if (v == 0) return "IDLE";
        if (v == 1) return "POS";
        if (v == 2) return "LOAD";
        return "RAW_" + v;
    }
    static void Log(string msg) {
        string line = "[" + Iso(DateTime.Now) + "] " + msg;
        lock (logLock) {
            try { Console.Error.WriteLine(line); } catch { }
            try { if (logW != null) { logW.WriteLine(line); logW.Flush(); } } catch { }
        }
    }
    static void WriteProto(string json) {
        lock (protoLock) { proto.WriteLine(json); proto.Flush(); }
    }
    static void EventBridge(string kind, Dictionary<string, object> data) {
        try {
            if (data == null) data = new Dictionary<string, object>();
            data["event"] = kind; data["ts_local"] = Iso(DateTime.Now);
            string line = MiniJson.Serialize(data);
            lock (logLock) { if (bridgeEvents != null) { bridgeEvents.WriteLine(line); bridgeEvents.Flush(); } }
            Log("EVENT " + line);
        } catch { }
    }
    static int Call(string name, string args, Func<int> fn) {
        Stopwatch sw = Stopwatch.StartNew(); int rc = -999999; string err = null;
        try { rc = fn(); } catch (Exception ex) { err = ex.GetType().FullName + ": " + ex.Message; }
        sw.Stop();
        long seq; lock (callLock) { seq = ++callSeq; }
        var r = new Dictionary<string, object> { { "seq", seq }, { "ts_local", Iso(DateTime.Now) }, { "name", name }, { "args", args }, { "rc", rc }, { "rc_name", err == null ? ErrName(rc) : "EXCEPTION" }, { "elapsed_ms", sw.ElapsedMilliseconds } };
        if (err != null) r["exception"] = err;
        try { lock (callLock) { if (bridgeCalls != null) { bridgeCalls.WriteLine(MiniJson.Serialize(r)); bridgeCalls.Flush(); } } } catch { }
        if (err != null || rc != 0) Log("CALL " + name + "(" + args + ") -> " + rc + " " + (err ?? ErrName(rc)));
        return rc;
    }
    static void PollEvents() { try { if (e != null) e.Eh.ThreadPollHdlr(); } catch { } }

    // --- event handlers ---
    static int OnLine(DoPE.LineState s, object p) { EventBridge("OnLine", new Dictionary<string, object> { { "line_state", s.ToString() } }); return 0; }
    static int OnCmdErr(ref DoPE.OnCommandError m, object p) { EventBridge("OnCommandError", new Dictionary<string, object> { { "command", m.CommandNumber }, { "error", m.ErrorNumber.ToString() }, { "tan", m.usTAN } }); return 0; }
    static int OnRtErr(ref DoPE.OnRuntimeError m, object p) { EventBridge("OnRuntimeError", new Dictionary<string, object> { { "doPE_error", m.DoPError.ToString() }, { "error_number", m.ErrorNumber.ToString() }, { "time_s", m.Time }, { "tan", m.usTAN } }); return 0; }
    static int OnSys(ref DoPE.OnSystemMsg m, object p) { EventBridge("OnSystemMsg", new Dictionary<string, object> { { "doPE_error", m.DoPError.ToString() }, { "msg_number", m.MsgNumber.ToString() }, { "time_s", m.Time }, { "text", m.Text } }); return 0; }
    static int OnIoSHalt(ref DoPE.OnIoSHaltMsg m, object p) { EventBridge("OnIoSHaltMsg", new Dictionary<string, object> { { "doPE_error", m.DoPError.ToString() }, { "upper", m.Upper }, { "time_s", m.Time }, { "control", m.Control.ToString() }, { "position", m.Position }, { "tan", m.usTAN } }); return 0; }
    static int OnGuard(ref DoPE.OnGuardMsg m, object p) { EventBridge("OnGuardMsg", new Dictionary<string, object> { { "doPE_error", m.DoPError.ToString() }, { "trigger", m.Trigger.ToString() }, { "time_s", m.Time }, { "trigger_sensor", m.TriggerSensor.ToString() }, { "trigger_value", m.TriggerValue }, { "trigger_limit", m.TriggerLimit }, { "tan", m.usTAN } }); return 0; }
    static int OnCheck(ref DoPE.OnCheckMsg m, object p) { EventBridge("OnCheckMsg", new Dictionary<string, object> { { "doPE_error", m.DoPError.ToString() }, { "time_s", m.Time }, { "check_id", m.CheckId.ToString() }, { "position", m.Position }, { "sensor", m.SensorNo.ToString() }, { "tan", m.usTAN } }); return 0; }
    static int OnSft(ref DoPE.OnSftMsg m, object p) { EventBridge("OnSftMsg", new Dictionary<string, object> { { "doPE_error", m.DoPError.ToString() }, { "upper", m.Upper }, { "time_s", m.Time }, { "control", m.Control.ToString() }, { "position", m.Position }, { "tan", m.usTAN } }); return 0; }
    static int OnOverflow(int code, object p) { EventBridge("OnOverflow", new Dictionary<string, object> { { "code", code } }); return 0; }
    static int OnPos(ref DoPE.OnPosMsg m, object p) { EventBridge("OnPosMsg", new Dictionary<string, object> { { "doPE_error", m.DoPError.ToString() }, { "time_s", m.Time }, { "control", m.Control.ToString() }, { "position", m.Position }, { "dest_control", m.DControl.ToString() }, { "destination", m.Destination }, { "tan", m.usTAN } }); return 0; }

    // --- argument helpers ---
    static double DArg(Dictionary<string, object> d, string k, double def) {
        if (d == null || !d.ContainsKey(k) || d[k] == null) return def;
        double v = Convert.ToDouble(d[k], Inv);
        if (double.IsNaN(v) || double.IsInfinity(v)) throw new BridgeError("BAD_REQUEST", "parameter " + k + " must be finite");
        return v;
    }
    static int IArg(Dictionary<string, object> d, string k, int def) {
        if (d == null || !d.ContainsKey(k) || d[k] == null) return def;
        return Convert.ToInt32(d[k], Inv);
    }
    static string SArg(Dictionary<string, object> d, string k, string def) {
        if (d == null || !d.ContainsKey(k) || d[k] == null) return def;
        return Convert.ToString(d[k], Inv);
    }
    static bool BArg(Dictionary<string, object> d, string k, bool def) {
        if (d == null || !d.ContainsKey(k) || d[k] == null) return def;
        return Convert.ToBoolean(d[k], Inv);
    }
    static void RequireMotion() { if (!allowMotion) throw new BridgeError("MOTION_DISABLED", "Bridge started without --allow-motion; set LF5504_MCP_ENABLE_MOTION=1 and explicit confirm=true is required at MCP layer."); }
    static void RequireIdle() { if (sineActive) throw new BridgeError("BUSY", "A sine session is active; only status/sine_status/stop_motion/safe_shutdown/ping are accepted."); }

    // --- DoPE data helpers ---
    static DoPE.Data ReadCurrent(string label) {
        DoPE.Data d = new DoPE.Data();
        int rc = Call("Data.CurrentData", label, () => (int)e.Data.CurrentData(ref d));
        if (rc != 0) throw new BridgeError("DOPE_ERROR", "Data.CurrentData failed: " + rc + " " + ErrName(rc));
        return d;
    }
    static bool TryReadCurrent(out DoPE.Data d) {
        d = new DoPE.Data();
        try { int rc = (int)e.Data.CurrentData(ref d); return rc == 0; } catch { return false; }
    }
    static int DrainData(int max) {
        int n = 0;
        for (int i = 0; i < max; i++) {
            try { DoPE.Data d = new DoPE.Data(); int rc = (int)e.Data.GetData(ref d); if (rc != 0) break; n++; } catch { break; }
        }
        return n;
    }
    static bool SettleRate() {
        long pre = 0; double prev = double.NaN, first = double.NaN, last = double.NaN;
        Stopwatch sw = Stopwatch.StartNew(); bool settled = false;
        while (sw.ElapsedMilliseconds < 3000) {
            DoPE.Data d = new DoPE.Data(); int rc = (int)e.Data.GetData(ref d);
            if (rc == 0) { if (pre == 0) first = d.Time; last = d.Time; pre++; if (!double.IsNaN(prev) && d.Time - prev >= rate * 0.5) { settled = true; break; } prev = d.Time; }
            else if (rc == 32769) Thread.Sleep(1);
            else break;
        }
        Log("RATE settle=" + settled + " preroll=" + pre);
        return settled;
    }
    static bool DriveOn(DoPE.Data d) { return (U16(d.OutSignals) & (int)DoPE.O_SIG.DRIVE_ENABLE) != 0; }
    static bool HighPressure(DoPE.Data d) { return (U16(d.CtrlState2) & (int)DoPE.CTRL2.HIGH_PRESSURE) != 0; }
    static bool Alarm(DoPE.Data d) { return (U16(d.CtrlState2) & (int)DoPE.CTRL2.ERROR) != 0 || U16(d.SafetyState) != 0 || d.ModuleError != 0 || U16(d.UpperLimits) != 0 || U16(d.LowerLimits) != 0; }

    static Dictionary<string, object> LimitSide(DoPE.CtrlParameter cp, int rc) {
        return new Dictionary<string, object> {
            { "upper", cp.UpperSoftEnd }, { "lower", cp.LowerSoftEnd },
            { "reaction", (int)cp.SoftEndReaktion },
            { "reaction_name", Enum.GetName(typeof(DoPE.REACT), (int)cp.SoftEndReaktion) ?? ("RAW_" + cp.SoftEndReaktion) }
        };
    }
    static Dictionary<string, object> ReadLimits() {
        DoPE.CtrlParameter pp = new DoPE.CtrlParameter(), pl = new DoPE.CtrlParameter();
        int rp = Call("Ctrl.RdCtrlParameter", "POS", () => (int)e.Ctrl.RdCtrlParameter(DoPE.CTRL.POS, ref pp));
        int rl = Call("Ctrl.RdCtrlParameter", "LOAD", () => (int)e.Ctrl.RdCtrlParameter(DoPE.CTRL.LOAD, ref pl));
        if (rp != 0 || rl != 0) throw new BridgeError("DOPE_ERROR", "Ctrl.RdCtrlParameter failed: pos=" + ErrName(rp) + " load=" + ErrName(rl));
        return new Dictionary<string, object> {
            { "pos", new Dictionary<string, object> { { "upper_m", pp.UpperSoftEnd }, { "lower_m", pp.LowerSoftEnd }, { "upper_mm", pp.UpperSoftEnd * 1000.0 }, { "lower_mm", pp.LowerSoftEnd * 1000.0 }, { "reaction", (int)pp.SoftEndReaktion }, { "reaction_name", Enum.GetName(typeof(DoPE.REACT), (int)pp.SoftEndReaktion) ?? ("RAW_" + pp.SoftEndReaktion) } } },
            { "load", new Dictionary<string, object> { { "upper_n", pl.UpperSoftEnd }, { "lower_n", pl.LowerSoftEnd }, { "reaction", (int)pl.SoftEndReaktion }, { "reaction_name", Enum.GetName(typeof(DoPE.REACT), (int)pl.SoftEndReaktion) ?? ("RAW_" + pl.SoftEndReaktion) } } }
        };
    }
    static Dictionary<string, object> ReadTare() {
        double ts = double.NaN, tf = double.NaN;
        int rs = Call("Tare.TareGetValue", "SENSOR_S", () => (int)e.Tare.TareGetValue(DoPE.SENSOR.SENSOR_S, ref ts));
        int rf = Call("Tare.TareGetValue", "SENSOR_F", () => (int)e.Tare.TareGetValue(DoPE.SENSOR.SENSOR_F, ref tf));
        return new Dictionary<string, object> { { "pos_m", rs == 0 ? (object)ts : null }, { "load_N", rf == 0 ? (object)tf : null } };
    }
    static Dictionary<string, object> MotionBits(int c1, bool sineMoving) {
        bool up = (c1 & (int)DoPE.CTRL1.UP) != 0, down = (c1 & (int)DoPE.CTRL1.DOWN) != 0;
        return new Dictionary<string, object> {
            { "move", sineMoving || up || down }, { "up", up }, { "down", down }
        };
    }
    static Dictionary<string, object> SnapshotFromData(DoPE.Data d) {
        int c1 = U16(d.CtrlState1), c2 = U16(d.CtrlState2), saf = U16(d.SafetyState), ins = U16(d.InSignals), outs = U16(d.OutSignals);
        var o = new Dictionary<string, object> {
            { "local_time", Iso(DateTime.Now) }, { "api_time_s", d.Time }, { "F_N", d.Sensor[1] }, { "S_mm", d.Sensor[0] * 1000.0 }, { "cycles", d.Cycles },
            { "drive_on", DriveOn(d) }, { "high_pressure", HighPressure(d) },
            { "active_ctrl", Convert.ToInt32(d.ActiveCtrl) }, { "active_ctrl_name", ActiveCtrlName(Convert.ToInt32(d.ActiveCtrl)) },
            { "ctrl1", c1 }, { "ctrl2", c2 }, { "safety", saf }, { "in_signals", ins }, { "out_signals", outs },
            { "command", d.Command }, { "feedback", d.Feedback }, { "output", d.Output },
            { "state_text", StateText(d) }, { "motion_bits", MotionBits(c1, sineActive) }, { "sine_active", sineActive }
        };
        try { o["limits"] = sineActive ? cachedLimits : ReadLimits(); } catch { o["limits"] = sineActive ? cachedLimits : null; }
        try { o["tare"] = sineActive ? cachedTare : ReadTare(); } catch { o["tare"] = sineActive ? cachedTare : null; }
        o["sine"] = SineSummary();
        return o;
    }
    static Dictionary<string, object> SnapshotFromShared() {
        var o = new Dictionary<string, object> {
            { "local_time", Iso(DateTime.Now) }, { "api_time_s", shApiTime }, { "F_N", shF }, { "S_mm", shS }, { "cycles", shCycles },
            { "drive_on", (shOut & (int)DoPE.O_SIG.DRIVE_ENABLE) != 0 }, { "high_pressure", (shC2 & (int)DoPE.CTRL2.HIGH_PRESSURE) != 0 },
            { "active_ctrl", shActive }, { "active_ctrl_name", ActiveCtrlName(shActive) },
            { "ctrl1", shC1 }, { "ctrl2", shC2 }, { "safety", shSaf }, { "in_signals", shIn }, { "out_signals", shOut },
            { "command", shCmd }, { "feedback", shFb }, { "output", shOutp },
            { "state_text", shStateText }, { "motion_bits", MotionBits(shC1, sineActive) }, { "sine_active", sineActive }, { "limits", cachedLimits }, { "tare", cachedTare }
        };
        o["sine"] = SineSummary();
        return o;
    }
    static Dictionary<string, object> Snapshot() {
        if (sineActive) return SnapshotFromShared();
        return SnapshotFromData(ReadCurrent("status"));
    }
    static void UpdateShared(DoPE.Data d) {
        lock (sineLock) {
            shF = d.Sensor[1]; shS = d.Sensor[0] * 1000.0; shCycles = d.Cycles; shApiTime = d.Time;
            shC1 = U16(d.CtrlState1); shC2 = U16(d.CtrlState2); shSaf = U16(d.SafetyState); shIn = U16(d.InSignals); shOut = U16(d.OutSignals);
            shActive = Convert.ToInt32(d.ActiveCtrl); shCmd = d.Command; shFb = d.Feedback; shOutp = d.Output;
            shBitOut0 = (d.BitOut != null && d.BitOut.Length > 0) ? U16(d.BitOut[0]) : 0;
            shStateText = StateText(d);
            if (!double.IsNaN(shF)) { if (double.IsNaN(sineFmin) || shF < sineFmin) sineFmin = shF; if (double.IsNaN(sineFmax) || shF > sineFmax) sineFmax = shF; }
        }
    }
    static Dictionary<string, object> SineSummary() {
        if (!sineActive && lastSineSummary != null) return lastSineSummary;
        if (sineActive || sineSessionId != null) {
            int target, observed; string state, guard, err, sid, sdir;
            double f, s, fmin, fmax; lock (sineLock) { target = sineTargetCycles; observed = sineCyclesObserved; state = sineState; guard = sineGuard; err = sineError; sid = sineSessionId; sdir = sineSessionDir; f = shF; s = shS; fmin = sineFmin; fmax = sineFmax; }
            double elapsed = sineStartUtc == DateTime.MinValue ? 0.0 : Math.Max(0.0, (DateTime.UtcNow - sineStartUtc).TotalSeconds);
            return new Dictionary<string, object> {
                { "session_id", sid }, { "session_dir", sdir }, { "state", state }, { "active", sineActive },
                { "target_cycles", target }, { "cycles_observed", observed },
                { "F_N", f }, { "S_mm", s }, { "F_min_N", fmin }, { "F_max_N", fmax }, { "elapsed_s", elapsed },
                { "guard", guard }, { "error", err }, { "stop_requested", sineStopRequested }, { "shutdown_requested", sineShutdownRequested },
                { "files", new Dictionary<string, object> { { "phase_csv", sdir == null ? null : Path.Combine(sdir, "sine_phase_samples.csv") }, { "hold_csv", sdir == null ? null : (File.Exists(Path.Combine(sdir, "sine_hold_samples.csv")) ? Path.Combine(sdir, "sine_hold_samples.csv") : null) }, { "meta_json", sdir == null ? null : Path.Combine(sdir, "sine_meta.json") } } }
            };
        }
        return lastSineSummary;
    }

    // --- connection ---
    static void Connect() {
        int rc = Call("DoPE.CheckApi", "10.23", () => (int)DoPE.CheckApi("10.23"));
        if (rc != 0) throw new BridgeError("DOPE_ERROR", "DoPE.CheckApi failed: " + ErrName(rc));
        byte[] mac = new byte[6]; for (int i = 0; i < 6; i++) mac[i] = Convert.ToByte("88AEDD4776D0".Substring(i * 2, 2), 16);
        rc = Call("DoPEDefineNIC", "port=0x200", () => DoPEDefineNIC(0x200, mac));
        if (rc != 0) throw new BridgeError("DOPE_ERROR", "DoPEDefineNIC failed: " + ErrName(rc));
        rc = Call("DoPE.IgnoreTcpIpNIC", "false", () => (int)DoPE.IgnoreTcpIpNIC(false));
        if (rc != 0) throw new BridgeError("DOPE_ERROR", "DoPE.IgnoreTcpIpNIC failed: " + ErrName(rc));
        Stopwatch sw = Stopwatch.StartNew();
        e = new Edc(DoPE.OpenBy.FunctionId, 1);
        sw.Stop();
        Log("Edc ctor " + sw.ElapsedMilliseconds + "ms");
        if (!e.IsConnected()) throw new BridgeError("NOT_CONNECTED", "Edc is not connected");
        e.Eh.OnLineHdlr += OnLine; e.Eh.OnCommandErrorHdlr += OnCmdErr; e.Eh.OnRuntimeErrorHdlr += OnRtErr;
        e.Eh.OnSystemMsgHdlr += OnSys; e.Eh.OnIoSHaltMsgHdlr += OnIoSHalt; e.Eh.OnGuardMsgHdlr += OnGuard;
        e.Eh.OnCheckMsgHdlr += OnCheck; e.Eh.OnSftMsgHdlr += OnSft; e.Eh.OnOverflowHdlr += OnOverflow; e.Eh.OnPosMsgHdlr += OnPos;
        PollEvents();
        rc = Call("Setup.Initialize", "", () => (int)e.Setup.Initialize());
        if (rc != 0) throw new BridgeError("DOPE_ERROR", "Setup.Initialize failed: " + ErrName(rc));
        PollEvents();
        rc = Call("Data.SetDataTransmissionRate", rate.ToString("R", Inv), () => (int)e.Data.SetDataTransmissionRate(rate));
        if (rc != 0) throw new BridgeError("DOPE_ERROR", "SetDataTransmissionRate failed: " + ErrName(rc));
        SettleRate();
        connected = true;
    }
    static void RestoreRateAndDispose() {
        try { if (e != null) { Call("Data.SetDataTransmissionRate", "0.0001 (machine default)", () => (int)e.Data.SetDataTransmissionRate(0.0001)); } } catch { }
        try { if (e != null) { Call("Edc.Dispose", "", () => { e.Dispose(); return 0; }); } } catch { }
        e = null; connected = false;
    }

    // --- motion helpers ---
    static void StopMotionInternal() {
        short tan = -1;
        int rc = Call("Move.SHalt", "", () => (int)e.Move.SHalt(ref tan));
        if (rc != 0) { short tan2 = -1; Call("Move.Halt", "CTRL.LOAD", () => (int)e.Move.Halt(DoPE.CTRL.LOAD, ref tan2)); }
        PollEvents();
    }
    static void SafeShutdownInternal() {
        try { Call("IoSignal.IOHighPressureSet", "false", () => (int)e.IoSignal.IOHighPressureSet(false)); } catch { }
        PollEvents();
        try { Call("Move.Off", "", () => (int)e.Move.Off()); } catch { }
        PollEvents();
    }
    static void WaitAfterOnOff() { for (int i = 0; i < 10; i++) { PollEvents(); Thread.Sleep(100); DrainData(50); } }

    // --- command handlers ---
    static Dictionary<string, object> CmdOn() {
        RequireMotion(); RequireIdle();
        DoPE.Data d = ReadCurrent("before on");
        if (DriveOn(d) && (U16(d.CtrlState1) & (int)(DoPE.CTRL1.UP | DoPE.CTRL1.DOWN)) == 0 && U16(d.SafetyState) == 0) return new Dictionary<string, object> { { "already_on", true }, { "snapshot", SnapshotFromData(d) } };
        if (U16(d.SafetyState) != 0 || U16(d.CtrlState2) != 0 || d.ModuleError != 0) throw new BridgeError("PRECONDITION", "Controller not in safe idle state before ON: " + StateText(d));
        int rc = Call("Move.On", "", () => (int)e.Move.On());
        if (rc != 0) throw new BridgeError("DOPE_ERROR", "Move.On failed: " + ErrName(rc));
        WaitAfterOnOff();
        DoPE.Data d2 = ReadCurrent("after on");
        if (!DriveOn(d2)) throw new BridgeError("DOPE_ERROR", "ON not confirmed (OutSignals DRIVE_ENABLE not set): " + StateText(d2));
        return new Dictionary<string, object> { { "snapshot", SnapshotFromData(d2) } };
    }
    static Dictionary<string, object> CmdOff() {
        RequireMotion(); RequireIdle();
        DoPE.Data d = ReadCurrent("before off");
        if (!DriveOn(d) && U16(d.CtrlState2) == 0) return new Dictionary<string, object> { { "already_off", true }, { "snapshot", SnapshotFromData(d) } };
        SafeShutdownInternal(); WaitAfterOnOff();
        DoPE.Data d2 = ReadCurrent("after off");
        return new Dictionary<string, object> { { "snapshot", SnapshotFromData(d2) } };
    }
    static Dictionary<string, object> CmdHigh(bool high) {
        RequireMotion(); RequireIdle();
        DoPE.Data d = ReadCurrent("before pressure");
        if (high && !DriveOn(d)) throw new BridgeError("PRECONDITION", "Drive must be ON before switching to HIGH pressure");
        if (HighPressure(d) == high) return new Dictionary<string, object> { { "already", true }, { "snapshot", SnapshotFromData(d) } };
        int rc = Call("IoSignal.IOHighPressureSet", high ? "true" : "false", () => (int)e.IoSignal.IOHighPressureSet(high));
        if (rc != 0) throw new BridgeError("DOPE_ERROR", "IOHighPressureSet failed: " + ErrName(rc));
        WaitAfterOnOff();
        DoPE.Data d2 = ReadCurrent("after pressure");
        if (HighPressure(d2) != high) throw new BridgeError("DOPE_ERROR", "Pressure bit not confirmed after IOHighPressureSet(" + (high ? "true" : "false") + "): " + StateText(d2));
        return new Dictionary<string, object> { { "snapshot", SnapshotFromData(d2) } };
    }
    static void ValidateWorkingLimits(DoPE.Data d, double posUpperM, double posLowerM, double loadUpperN, double loadLowerN) {
        if (posUpperM <= 0 || posLowerM >= 0) throw new BridgeError("BAD_REQUEST", "POS protect limits must straddle 0: lower<0<upper (m)");
        if (posUpperM > 0.075 || posLowerM < -0.075) throw new BridgeError("BAD_REQUEST", "POS protect limits must be within +/-75 mm");
        if (loadUpperN <= 0 || loadLowerN >= 0) throw new BridgeError("BAD_REQUEST", "LOAD protect limits must straddle 0: lower<0<upper (N)");
        if (loadUpperN > 55000 || loadLowerN < -55000) throw new BridgeError("BAD_REQUEST", "LOAD protect limits must be within +/-55000 N");
        double s = d.Sensor[0] * 1000.0, f = d.Sensor[1];
        if (s <= posLowerM * 1000.0 || s >= posUpperM * 1000.0) throw new BridgeError("PRECONDITION", "Current position S_mm=" + s.ToString("F3", Inv) + " is outside proposed protect limits");
        if (f <= loadLowerN || f >= loadUpperN) throw new BridgeError("PRECONDITION", "Current load F_N=" + f.ToString("F3", Inv) + " is outside proposed protect limits");
    }
    static Dictionary<string, object> CmdMoveZero(Dictionary<string, object> req) {
        RequireMotion(); RequireIdle();
        string target = SArg(req, "target", "load").ToLowerInvariant();
        DoPE.Data d = ReadCurrent("before move_zero");
        if (!DriveOn(d)) throw new BridgeError("PRECONDITION", "Drive must be ON for move_zero");
        if (!HighPressure(d)) throw new BridgeError("PRECONDITION", "HIGH pressure must be selected for move_zero");
        double timeoutDefault;
        double start;
        if (target == "load") {
            double speed = DArg(req, "speed", 50.0);
            if (speed <= 0 || speed > 500.0) throw new BridgeError("BAD_REQUEST", "load speed must be in (0,500] N/s");
            start = d.Sensor[1];
            double guard = DArg(req, "guard_n", Math.Max(3200.0, Math.Abs(start) + 500.0));
            guard = Math.Max(guard, Math.Abs(start) + 100.0);
            timeoutDefault = Math.Min(180.0, Math.Max(10.0, Math.Abs(start) / speed + 10.0));
            double timeout = DArg(req, "timeout_s", timeoutDefault);
            if (timeout <= 0 || timeout > 300) throw new BridgeError("BAD_REQUEST", "timeout_s must be in (0,300]");
            if ((U16(d.CtrlState1) & (int)(DoPE.CTRL1.UP | DoPE.CTRL1.DOWN)) != 0) throw new BridgeError("PRECONDITION", "Controller reports motion already active: " + StateText(d));
            short tan = -1;
            int rc = Call("Move.Pos", "CTRL.LOAD speed=" + speed.ToString("R", Inv) + " N/s dest=0.0 N", () => (int)e.Move.Pos(DoPE.CTRL.LOAD, speed, 0.0, ref tan));
            if (rc != 0) throw new BridgeError("DOPE_ERROR", "Move.Pos(LOAD) failed: " + ErrName(rc));
            Stopwatch sw = Stopwatch.StartNew(); int stable = 0; double f = start, s = d.Sensor[0] * 1000.0; bool guardHit = false;
            while (sw.Elapsed.TotalSeconds < timeout) {
                Thread.Sleep(50); PollEvents(); DrainData(50);
                DoPE.Data dm; if (!TryReadCurrent(out dm)) continue;
                f = dm.Sensor[1]; s = dm.Sensor[0] * 1000.0;
                if (Math.Abs(f) <= 3.0) stable++; else stable = 0;
                if (Math.Abs(f) > guard || Math.Abs(s) > 74.0 || Alarm(dm)) { guardHit = true; break; }
                if (stable >= 2) break;
            }
            if (guardHit || stable < 2) {
                StopMotionInternal(); SafeShutdownInternal(); WaitAfterOnOff();
                throw new BridgeError(guardHit ? "GUARD" : "TIMEOUT", "move_zero(load) failed: F_N=" + f.ToString("F2", Inv) + " S_mm=" + s.ToString("F3", Inv) + (guardHit ? " (guard)" : " (timeout)") + "; drive was safely turned LOW/OFF");
            }
            PollEvents(); Thread.Sleep(150);
            DoPE.Data dfinal = ReadCurrent("after move_zero load");
            return new Dictionary<string, object> { { "target", "load" }, { "F_N", dfinal.Sensor[1] }, { "S_mm", dfinal.Sensor[0] * 1000.0 }, { "elapsed_s", sw.Elapsed.TotalSeconds }, { "snapshot", SnapshotFromData(dfinal) } };
        } else if (target == "position") {
            double speedMmMin = DArg(req, "speed", 1000.0);
            if (speedMmMin <= 0 || speedMmMin > 6000.0) throw new BridgeError("BAD_REQUEST", "position speed must be in (0,6000] mm/min");
            double speedMps = speedMmMin / 60000.0;
            start = d.Sensor[0] * 1000.0;
            double guardN = DArg(req, "guard_n", 5000.0);
            double guardMm = DArg(req, "guard_mm", 75.0);
            timeoutDefault = Math.Min(180.0, Math.Max(10.0, Math.Abs(start) / (speedMmMin / 60.0) + 10.0));
            double timeout = DArg(req, "timeout_s", timeoutDefault);
            if (timeout <= 0 || timeout > 300) throw new BridgeError("BAD_REQUEST", "timeout_s must be in (0,300]");
            if ((U16(d.CtrlState1) & (int)(DoPE.CTRL1.UP | DoPE.CTRL1.DOWN)) != 0) throw new BridgeError("PRECONDITION", "Controller reports motion already active: " + StateText(d));
            short tan = -1;
            int rc = Call("Move.Pos", "CTRL.POS speed=" + speedMps.ToString("R", Inv) + " m/s dest=0.0 m", () => (int)e.Move.Pos(DoPE.CTRL.POS, speedMps, 0.0, ref tan));
            if (rc != 0) throw new BridgeError("DOPE_ERROR", "Move.Pos(POS) failed: " + ErrName(rc));
            Stopwatch sw = Stopwatch.StartNew(); int stable = 0; double f = d.Sensor[1], s = start; bool guardHit = false;
            while (sw.Elapsed.TotalSeconds < timeout) {
                Thread.Sleep(50); PollEvents(); DrainData(50);
                DoPE.Data dm; if (!TryReadCurrent(out dm)) continue;
                f = dm.Sensor[1]; s = dm.Sensor[0] * 1000.0;
                if (Math.Abs(s) <= 1.0) stable++; else stable = 0;
                if (Math.Abs(f) > guardN || Math.Abs(s) > guardMm || Alarm(dm)) { guardHit = true; break; }
                if (stable >= 2) break;
            }
            if (guardHit || stable < 2) {
                StopMotionInternal(); SafeShutdownInternal(); WaitAfterOnOff();
                throw new BridgeError(guardHit ? "GUARD" : "TIMEOUT", "move_zero(position) failed: F_N=" + f.ToString("F2", Inv) + " S_mm=" + s.ToString("F3", Inv) + (guardHit ? " (guard)" : " (timeout)") + "; drive was safely turned LOW/OFF");
            }
            PollEvents(); Thread.Sleep(150);
            DoPE.Data dfinal = ReadCurrent("after move_zero position");
            return new Dictionary<string, object> { { "target", "position" }, { "F_N", dfinal.Sensor[1] }, { "S_mm", dfinal.Sensor[0] * 1000.0 }, { "elapsed_s", sw.Elapsed.TotalSeconds }, { "snapshot", SnapshotFromData(dfinal) } };
        }
        throw new BridgeError("BAD_REQUEST", "target must be 'load' or 'position'");
    }
    static Dictionary<string, object> CmdTare(Dictionary<string, object> req) {
        RequireMotion(); RequireIdle();
        string sensor = SArg(req, "sensor", "").ToLowerInvariant();
        bool enable = BArg(req, "enable", true);
        if (sensor != "pos" && sensor != "load" && sensor != "both") throw new BridgeError("BAD_REQUEST", "sensor must be pos|load|both");
        if (sensor == "pos" || sensor == "both") { int rc = Call("Tare.Tare", "SENSOR_S " + (enable ? "true" : "false"), () => (int)e.Tare.Tare(DoPE.SENSOR.SENSOR_S, enable)); if (rc != 0) throw new BridgeError("DOPE_ERROR", "Tare(SENSOR_S) failed: " + ErrName(rc)); Thread.Sleep(250); }
        if (sensor == "load" || sensor == "both") { int rc = Call("Tare.Tare", "SENSOR_F " + (enable ? "true" : "false"), () => (int)e.Tare.Tare(DoPE.SENSOR.SENSOR_F, enable)); if (rc != 0) throw new BridgeError("DOPE_ERROR", "Tare(SENSOR_F) failed: " + ErrName(rc)); Thread.Sleep(250); }
        PollEvents();
        DoPE.Data d = ReadCurrent("after tare");
        return new Dictionary<string, object> { { "sensor", sensor }, { "enable", enable }, { "tare", ReadTare() }, { "F_N", d.Sensor[1] }, { "S_mm", d.Sensor[0] * 1000.0 }, { "limits", ReadLimits() }, { "snapshot", SnapshotFromData(d) } };
    }
    static Dictionary<string, object> CmdGetLimits() {
        if (sineActive) return cachedLimits ?? new Dictionary<string, object>();
        return ReadLimits();
    }
    static Dictionary<string, object> CmdSetLimits(Dictionary<string, object> req) {
        RequireMotion(); RequireIdle();
        double pu = DArg(req, "pos_upper_mm", double.NaN), pl = DArg(req, "pos_lower_mm", double.NaN), lu = DArg(req, "load_upper_n", double.NaN), ll = DArg(req, "load_lower_n", double.NaN);
        if (double.IsNaN(pu) || double.IsNaN(pl) || double.IsNaN(lu) || double.IsNaN(ll)) throw new BridgeError("BAD_REQUEST", "pos_upper_mm, pos_lower_mm, load_upper_n, load_lower_n are required");
        string react = SArg(req, "reaction", "ACTION").ToUpperInvariant();
        DoPE.REACT r = react == "ACTION" ? DoPE.REACT.ACTION : (react == "STATUS" ? DoPE.REACT.STATUS : (DoPE.REACT)(-1));
        if ((int)r != (int)DoPE.REACT.ACTION && (int)r != (int)DoPE.REACT.STATUS) throw new BridgeError("BAD_REQUEST", "reaction must be ACTION or STATUS");
        DoPE.Data d = ReadCurrent("before set_limits");
        ValidateWorkingLimits(d, pu / 1000.0, pl / 1000.0, lu, ll);
        DoPE.CtrlParameter oldP = new DoPE.CtrlParameter(), oldL = new DoPE.CtrlParameter();
        Call("Ctrl.RdCtrlParameter", "POS before set", () => (int)e.Ctrl.RdCtrlParameter(DoPE.CTRL.POS, ref oldP));
        Call("Ctrl.RdCtrlParameter", "LOAD before set", () => (int)e.Ctrl.RdCtrlParameter(DoPE.CTRL.LOAD, ref oldL));
        int rcP = Call("Ctrl.Sft", "POS upper=" + pu.ToString("R", Inv) + " mm lower=" + pl.ToString("R", Inv) + " mm " + react, () => (int)e.Ctrl.Sft(DoPE.CTRL.POS, pu / 1000.0, pl / 1000.0, r));
        int rcL = Call("Ctrl.Sft", "LOAD upper=" + lu.ToString("R", Inv) + " N lower=" + ll.ToString("R", Inv) + " N " + react, () => (int)e.Ctrl.Sft(DoPE.CTRL.LOAD, lu, ll, r));
        DoPE.CtrlParameter np = new DoPE.CtrlParameter(), nl = new DoPE.CtrlParameter();
        int rp = Call("Ctrl.RdCtrlParameter", "POS after set", () => (int)e.Ctrl.RdCtrlParameter(DoPE.CTRL.POS, ref np));
        int rl = Call("Ctrl.RdCtrlParameter", "LOAD after set", () => (int)e.Ctrl.RdCtrlParameter(DoPE.CTRL.LOAD, ref nl));
        bool posOk = rp == 0 && Math.Abs(np.UpperSoftEnd - pu / 1000.0) <= 1e-6 && Math.Abs(np.LowerSoftEnd - pl / 1000.0) <= 1e-6 && (int)np.SoftEndReaktion == (int)r;
        bool loadOk = rl == 0 && Math.Abs(nl.UpperSoftEnd - lu) <= 0.5 && Math.Abs(nl.LowerSoftEnd - ll) <= 0.5 && (int)nl.SoftEndReaktion == (int)r;
        if (rcP != 0 || rcL != 0 || !posOk || !loadOk) {
            try { Call("Ctrl.Sft", "POS rollback", () => (int)e.Ctrl.Sft(DoPE.CTRL.POS, oldP.UpperSoftEnd, oldP.LowerSoftEnd, (DoPE.REACT)(int)oldP.SoftEndReaktion)); } catch { }
            try { Call("Ctrl.Sft", "LOAD rollback", () => (int)e.Ctrl.Sft(DoPE.CTRL.LOAD, oldL.UpperSoftEnd, oldL.LowerSoftEnd, (DoPE.REACT)(int)oldL.SoftEndReaktion)); } catch { }
            throw new BridgeError("DOPE_ERROR", "Protect Limit set/readback mismatch (rollback attempted): posOk=" + posOk + " loadOk=" + loadOk);
        }
        PollEvents();
        return new Dictionary<string, object> { { "ok", true }, { "limits", ReadLimits() }, { "pos_upper_mm", np.UpperSoftEnd * 1000.0 }, { "pos_lower_mm", np.LowerSoftEnd * 1000.0 }, { "load_upper_n", nl.UpperSoftEnd }, { "load_lower_n", nl.LowerSoftEnd }, { "reaction", react } };
    }
    static Dictionary<string, object> CmdCapture(Dictionary<string, object> req) {
        RequireIdle();
        double seconds = DArg(req, "seconds", 1.0);
        if (seconds < 1.0 || seconds > 60.0) throw new BridgeError("BAD_REQUEST", "seconds must be in [1,60]");
        string ts = DateTime.Now.ToString("yyyyMMdd_HHmmss", Inv);
        string path = Path.Combine(outRoot, "capture_" + ts + ".csv");
        StreamWriter sw = new StreamWriter(path, false, new UTF8Encoding(false)); sw.AutoFlush = true;
        sw.WriteLine("sample_seq,host_utc,host_local,host_elapsed_s,api_time_s,F_N,S_mm,Cycles,CtrlState1,CtrlState2,SafetyState,InSignals,OutSignals,ActiveCtrl,Command,Feedback,Output,state_text");
        for (int i = 0; i < 200; i++) { DrainData(20); if (i % 5 == 0) Thread.Sleep(5); }
        Stopwatch swt = Stopwatch.StartNew(); int n = 0; double fmin = double.MaxValue, fmax = double.MinValue, fsum = 0, smin = double.MaxValue, smax = double.MinValue; long other = 0; int firstCycles = -1, lastCycles = -1;
        while (swt.Elapsed.TotalSeconds < seconds) {
            bool got = false;
            for (int drain = 0; drain < 150; drain++) {
                DoPE.Data d = new DoPE.Data(); int rc = (int)e.Data.GetData(ref d);
                if (rc == 0) {
                    got = true; n++; DateTime now = DateTime.Now; double f = d.Sensor[1], s = d.Sensor[0] * 1000.0;
                    if (f < fmin) fmin = f; if (f > fmax) fmax = f; fsum += f; if (s < smin) smin = s; if (s > smax) smax = s;
                    if (firstCycles < 0) firstCycles = d.Cycles; lastCycles = d.Cycles;
                    sw.WriteLine(string.Join(",", new string[] { n.ToString(), now.ToUniversalTime().ToString("o", Inv), Iso(now), swt.Elapsed.TotalSeconds.ToString("F6", Inv), d.Time.ToString("R", Inv), f.ToString("R", Inv), s.ToString("R", Inv), d.Cycles.ToString(), U16(d.CtrlState1).ToString(), U16(d.CtrlState2).ToString(), U16(d.SafetyState).ToString(), U16(d.InSignals).ToString(), U16(d.OutSignals).ToString(), Convert.ToInt32(d.ActiveCtrl).ToString(), d.Command.ToString("R", Inv), d.Feedback.ToString("R", Inv), d.Output.ToString("R", Inv), "\"" + StateText(d) + "\"" }));
                } else if (rc == 32769) break; else { other++; break; }
            }
            PollEvents();
            if (!got) Thread.Sleep(1);
        }
        sw.Flush(); sw.Dispose();
        return new Dictionary<string, object> { { "file", path }, { "samples", n }, { "other_errors", other }, { "F_min_N", n > 0 ? (object)fmin : null }, { "F_max_N", n > 0 ? (object)fmax : null }, { "F_mean_N", n > 0 ? (object)(fsum / n) : null }, { "S_min_mm", n > 0 ? (object)smin : null }, { "S_max_mm", n > 0 ? (object)smax : null }, { "cycles_first", firstCycles }, { "cycles_last", lastCycles } };
    }
    static Dictionary<string, object> CmdStopMotion() {
        RequireMotion();
        if (sineActive) { sineStopRequested = true; return new Dictionary<string, object> { { "stop_requested", true }, { "sine_active", true } }; }
        StopMotionInternal();
        DoPE.Data d = ReadCurrent("after stop_motion");
        return new Dictionary<string, object> { { "stop_requested", true }, { "snapshot", SnapshotFromData(d) } };
    }
    static Dictionary<string, object> CmdSafeShutdown() {
        RequireMotion();
        if (sineActive) { sineShutdownRequested = true; return new Dictionary<string, object> { { "shutdown_requested", true }, { "sine_active", true } }; }
        StopMotionInternal();
        SafeShutdownInternal(); WaitAfterOnOff();
        DoPE.Data d = ReadCurrent("after safe_shutdown");
        return new Dictionary<string, object> { { "shutdown_requested", true }, { "snapshot", SnapshotFromData(d) } };
    }
    static void SafeTeardownForEof() {
        try { if (connected) { if (sineActive) { sineShutdownRequested = true; if (sineThread != null) sineThread.Join(120000); } if (!sineActive && e != null) { SafeShutdownInternal(); } } } catch (Exception ex) { Log("EOF teardown: " + ex.Message); }
    }

    static void HandleEof() {
        Log("stdin EOF");
        if (sineActive) { sineShutdownRequested = true; if (sineThread != null) sineThread.Join(180000); }
        else { try { if (connected && e != null) SafeShutdownInternal(); } catch { } }
        exiting = true;
    }
    static bool ProcessLine(string line, out bool exitRequested) {
        exitRequested = false;
        object id = null;
        try {
            object parsed;
            try { parsed = jss.DeserializeObject(line); } catch (Exception ex) { throw new BridgeError("BAD_REQUEST", "invalid JSON: " + ex.Message); }
            Dictionary<string, object> req = parsed as Dictionary<string, object>;
            if (req == null) throw new BridgeError("BAD_REQUEST", "request must be a JSON object");
            if (req.ContainsKey("id")) id = req["id"];
            string cmd = SArg(req, "cmd", "");
            if (cmd == "") throw new BridgeError("BAD_REQUEST", "cmd is required");
            object result;
            switch (cmd) {
                case "ping": result = new Dictionary<string, object> { { "pong", true }, { "version", "0.1.0" }, { "allow_motion", allowMotion }, { "sine_active", sineActive } }; break;
                case "status": { Dictionary<string, object> snap = Snapshot(); snap["bridge_state"] = sineActive ? "sine" : (connected ? "connected" : "disconnected"); result = snap; break; }
                case "get_limits": result = CmdGetLimits(); break;
                case "on": result = CmdOn(); break;
                case "off": result = CmdOff(); break;
                case "high": result = CmdHigh(true); break;
                case "low": result = CmdHigh(false); break;
                case "move_zero": result = CmdMoveZero(req); break;
                case "tare": result = CmdTare(req); break;
                case "set_limits": result = CmdSetLimits(req); break;
                case "start_sine": result = CmdStartSine(req); break;
                case "sine_status": result = SineSummary(); break;
                case "stop_motion": result = CmdStopMotion(); break;
                case "safe_shutdown": result = CmdSafeShutdown(); break;
                case "capture": result = CmdCapture(req); break;
                case "shutdown":
                    RequireIdle();
                    if (e != null) { SafeShutdownInternal(); }
                    RestoreRateAndDispose();
                    result = new Dictionary<string, object> { { "bye", true } }; exitRequested = true; break;
                default: throw new BridgeError("BAD_REQUEST", "unknown cmd: " + cmd);
            }
            WriteProto(MiniJson.Serialize(new Dictionary<string, object> { { "id", id }, { "ok", true }, { "result", result } }));
            return true;
        } catch (BridgeError be) {
            WriteProto(MiniJson.Serialize(new Dictionary<string, object> { { "id", id }, { "ok", false }, { "error", new Dictionary<string, object> { { "code", be.Code }, { "message", be.Message } } } }));
            return false;
        } catch (Exception ex) {
            Log("INTERNAL " + ex.GetType().FullName + ": " + ex.Message + "\n" + ex.StackTrace);
            WriteProto(MiniJson.Serialize(new Dictionary<string, object> { { "id", id }, { "ok", false }, { "error", new Dictionary<string, object> { { "code", "INTERNAL" }, { "message", ex.GetType().Name + ": " + ex.Message } } } }));
            return false;
        }
    }

    static void ReaderLoop() {
        try {
            string line;
            while ((line = stdin.ReadLine()) != null) {
                lock (qLock) { cmdQueue.Enqueue(line); }
                qEvent.Set();
            }
        } catch (Exception ex) { Log("stdin reader: " + ex.Message); }
        lock (qLock) { cmdQueue.Enqueue(EOF); }
        qEvent.Set();
    }
    static void DrainIdle() {
        if (sineActive) return;
        try { DrainData(50); } catch { }
    }
    public static int Run(BridgeOptions opt) {
        outRoot = Path.GetFullPath(opt.OutDir);
        allowMotion = opt.AllowMotion;
        rate = opt.Rate;
        Directory.CreateDirectory(outRoot);
        proto = new StreamWriter(Console.OpenStandardOutput(), new UTF8Encoding(false)); proto.AutoFlush = true; proto.NewLine = "\n";
        logW = new StreamWriter(Path.Combine(outRoot, "bridge_log.txt"), true, new UTF8Encoding(false)); logW.AutoFlush = true;
        bridgeEvents = new StreamWriter(Path.Combine(outRoot, "bridge_events.jsonl"), true, new UTF8Encoding(false)); bridgeEvents.AutoFlush = true;
        bridgeCalls = new StreamWriter(Path.Combine(outRoot, "bridge_calls.jsonl"), true, new UTF8Encoding(false)); bridgeCalls.AutoFlush = true;
        stdin = new StreamReader(Console.OpenStandardInput(), new UTF8Encoding(false));
        jss = new JavaScriptSerializer(); jss.MaxJsonLength = int.MaxValue;
        Log("starting LF5504 DoPE bridge v0.1 out=" + outRoot + " allow_motion=" + allowMotion + " rate=" + rate + " dope_dir=" + dopeDir);
        try {
            Connect();
            Log("connected & initialized");
            WriteProto(MiniJson.Serialize(new Dictionary<string, object> { { "event", "ready" }, { "protocol", "lf5504-bridge/0.1" }, { "version", "0.1.0" }, { "allow_motion", allowMotion }, { "out", outRoot }, { "rate", rate } }));
        } catch (Exception ex) {
            Log("connect failed: " + ex);
            try { WriteProto(MiniJson.Serialize(new Dictionary<string, object> { { "event", "startup_error" }, { "message", ex.GetType().Name + ": " + ex.Message } })); } catch { }
            try { RestoreRateAndDispose(); } catch { }
            try { proto.Flush(); proto.Dispose(); } catch { }
            try { logW.Flush(); logW.Dispose(); } catch { }
            try { bridgeEvents.Flush(); bridgeEvents.Dispose(); } catch { }
            try { bridgeCalls.Flush(); bridgeCalls.Dispose(); } catch { }
            return 1;
        }
        Thread reader = new Thread(ReaderLoop); reader.IsBackground = true; reader.Start();
        while (true) {
            string line = null;
            lock (qLock) { if (cmdQueue.Count > 0) line = cmdQueue.Dequeue(); }
            if (line == null) {
                DrainIdle();
                qEvent.WaitOne(2);
                continue;
            }
            if (line == EOF) { HandleEof(); break; }
            bool exit = false;
            try { ProcessLine(line, out exit); } catch (Exception ex) { Log("ProcessLine outer: " + ex); }
            PollEvents();
            if (!sineActive) DrainIdle();
            if (exit) { exiting = true; break; }
            if (sineActive && sineThread != null && !sineThread.IsAlive) { /* thread will set sineActive=false */ }
        }
        try { if (sineActive) { sineShutdownRequested = true; if (sineThread != null) sineThread.Join(180000); } } catch { }
        try { if (connected && e != null) RestoreRateAndDispose(); } catch { }
        try { PollEvents(); } catch { }
        try { proto.Flush(); proto.Dispose(); } catch { }
        try { logW.Flush(); logW.Dispose(); } catch { }
        try { bridgeEvents.Flush(); bridgeEvents.Dispose(); } catch { }
        try { bridgeCalls.Flush(); bridgeCalls.Dispose(); } catch { }
        return 0;
    }
}
