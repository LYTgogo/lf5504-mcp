using System;
using System.Collections;
using System.Collections.Generic;
using System.Globalization;
using System.Reflection;
using System.Text;

public static class MiniJson {
    static readonly CultureInfo Inv = CultureInfo.InvariantCulture;

    public static object FromObject(object value) {
        if (value == null) return null;
        if (value is string || value is bool || value is byte || value is sbyte ||
            value is short || value is ushort || value is int || value is uint ||
            value is long || value is ulong || value is float || value is double ||
            value is decimal || value is char) return value;
        Type t = value.GetType();
        if (t.IsEnum) {
            string n = Enum.GetName(t, value);
            return n ?? (object)Convert.ToInt64(value, Inv);
        }
        IDictionary dict = value as IDictionary;
        if (dict != null) {
            var d = new Dictionary<string, object>();
            foreach (DictionaryEntry de in dict) d[Convert.ToString(de.Key, Inv)] = FromObject(de.Value);
            return d;
        }
        IEnumerable en = value as IEnumerable;
        if (en != null) {
            var l = new List<object>();
            foreach (object item in en) l.Add(FromObject(item));
            return l;
        }
        if (t.IsValueType || t.IsClass) {
            var d = new Dictionary<string, object>();
            foreach (FieldInfo f in t.GetFields(BindingFlags.Public | BindingFlags.Instance)) {
                if (f.FieldType == typeof(IntPtr) || f.FieldType == typeof(UIntPtr)) continue;
                object fv;
                try { fv = f.GetValue(value); } catch { continue; }
                d[f.Name] = FromObject(fv);
            }
            return d;
        }
        return Convert.ToString(value, Inv);
    }

    public static string Serialize(object value) {
        var sb = new StringBuilder();
        Write(sb, value, 0);
        return sb.ToString();
    }

    static void Write(StringBuilder sb, object value, int depth) {
        if (value == null) { sb.Append("null"); return; }
        if (value is string) { WriteString(sb, (string)value); return; }
        if (value is bool) { sb.Append((bool)value ? "true" : "false"); return; }
        if (value is char) { WriteString(sb, value.ToString()); return; }
        if (value is byte || value is sbyte || value is short || value is ushort || value is int || value is uint || value is long || value is ulong) {
            sb.Append(Convert.ToString(value, Inv)); return;
        }
        if (value is float) {
            float f = (float)value;
            if (float.IsNaN(f) || float.IsInfinity(f)) sb.Append("null"); else sb.Append(f.ToString("R", Inv));
            return;
        }
        if (value is double) {
            double d = (double)value;
            if (double.IsNaN(d) || double.IsInfinity(d)) sb.Append("null"); else sb.Append(d.ToString("R", Inv));
            return;
        }
        if (value is decimal) { sb.Append(((decimal)value).ToString(Inv)); return; }
        if (value is Enum) {
            WriteString(sb, value.ToString());
            return;
        }
        IDictionary dict = value as IDictionary;
        if (dict != null) {
            sb.Append("{");
            bool first = true;
            foreach (DictionaryEntry de in dict) {
                if (!first) sb.Append(",");
                first = false;
                WriteString(sb, Convert.ToString(de.Key, Inv));
                sb.Append(":");
                Write(sb, de.Value, depth + 1);
            }
            sb.Append("}");
            return;
        }
        IEnumerable en = value as IEnumerable;
        if (en != null) {
            sb.Append("[");
            bool first = true;
            foreach (object item in en) {
                if (!first) sb.Append(",");
                first = false;
                Write(sb, item, depth + 1);
            }
            sb.Append("]");
            return;
        }
        // Fallback for boxed structs/objects: public instance fields only.
        if (depth < 12) {
            Type t = value.GetType();
            if (t.IsValueType || t.IsClass) {
                sb.Append("{");
                bool first = true;
                foreach (FieldInfo f in t.GetFields(BindingFlags.Public | BindingFlags.Instance)) {
                    if (f.FieldType == typeof(IntPtr) || f.FieldType == typeof(UIntPtr)) continue;
                    object fv;
                    try { fv = f.GetValue(value); } catch { continue; }
                    if (!first) sb.Append(",");
                    first = false;
                    WriteString(sb, f.Name);
                    sb.Append(":");
                    Write(sb, fv, depth + 1);
                }
                sb.Append("}");
                return;
            }
        }
        WriteString(sb, Convert.ToString(value, Inv));
    }

    static void WriteString(StringBuilder sb, string s) {
        if (s == null) { sb.Append("null"); return; }
        sb.Append('"');
        foreach (char c in s) {
            switch (c) {
                case '"': sb.Append("\\\""); break;
                case '\\': sb.Append("\\\\"); break;
                case '\b': sb.Append("\\b"); break;
                case '\f': sb.Append("\\f"); break;
                case '\n': sb.Append("\\n"); break;
                case '\r': sb.Append("\\r"); break;
                case '\t': sb.Append("\\t"); break;
                default:
                    if (c < 0x20) sb.Append("\\u").Append(((int)c).ToString("x4"));
                    else sb.Append(c);
                    break;
            }
        }
        sb.Append('"');
    }
}
