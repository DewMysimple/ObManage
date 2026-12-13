// Drive only the vault manager and its newly opened folder picker in the bound client.
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using Accessibility;

public static class ObsidianFolderPicker
{
    private delegate bool VisitWindow(IntPtr window, IntPtr parameter);
    [DllImport("user32.dll")] private static extern bool EnumWindows(VisitWindow visit, IntPtr parameter);
    [DllImport("user32.dll")] private static extern uint GetWindowThreadProcessId(IntPtr window, out int pid);
    [DllImport("user32.dll")] private static extern bool IsWindowVisible(IntPtr window);
    [DllImport("user32.dll")] private static extern bool IsWindowEnabled(IntPtr window);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] private static extern int GetWindowText(IntPtr window, StringBuilder text, int count);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] private static extern int GetClassName(IntPtr window, StringBuilder text, int count);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] private static extern IntPtr FindWindowEx(IntPtr parent, IntPtr previous, string kind, string title);
    [DllImport("user32.dll")] private static extern IntPtr GetDlgItem(IntPtr window, int id);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] private static extern IntPtr SendMessageTimeout(IntPtr window, uint msg, IntPtr wParam, string value, uint flags, uint milliseconds, out IntPtr result);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] private static extern IntPtr SendMessageTimeout(IntPtr window, uint msg, IntPtr wParam, StringBuilder value, uint flags, uint milliseconds, out IntPtr result);
    [DllImport("user32.dll")] private static extern bool PostMessage(IntPtr window, uint msg, IntPtr wParam, IntPtr lParam);
    [DllImport("oleacc.dll")] private static extern int AccessibleObjectFromWindow(IntPtr window, uint objectId, ref Guid iid, [MarshalAs(UnmanagedType.Interface)] out IAccessible accessible);
    [DllImport("oleacc.dll")] private static extern int AccessibleChildren(IAccessible parent, int start, int count, [Out, MarshalAs(UnmanagedType.LPArray, SizeParamIndex = 2)] object[] items, out int actual);

    private static readonly HashSet<string> FolderHeadings = new HashSet<string>(StringComparer.OrdinalIgnoreCase) {
        "Open folder as vault", "Open folder as a vault", "Open local vault",
        "打开本地仓库", "打开文件夹作为仓库", "開啟本機儲存庫", "開啟本地儲存庫", "將資料夾開啟為儲存庫"
    };

    private static string Title(IntPtr window)
    {
        var text = new StringBuilder(512);
        GetWindowText(window, text, text.Capacity);
        return text.ToString();
    }

    private static string Class(IntPtr window)
    {
        var text = new StringBuilder(100);
        GetClassName(window, text, text.Capacity);
        return text.ToString();
    }

    private static List<IntPtr> Windows(int pid, string kind)
    {
        var matches = new List<IntPtr>();
        EnumWindows(delegate(IntPtr window, IntPtr unused) {
            int owner;
            GetWindowThreadProcessId(window, out owner);
            if (owner == pid && IsWindowVisible(window) && Class(window) == kind) matches.Add(window);
            return true;
        }, IntPtr.Zero);
        return matches;
    }

    private static IEnumerable<IAccessible> Children(IAccessible parent)
    {
        int count = parent.accChildCount, actual;
        if (count < 1) yield break;
        var children = new object[count];
        if (AccessibleChildren(parent, 0, count, children, out actual) < 0) yield break;
        for (int i = 0; i < actual; ++i) {
            var child = children[i] as IAccessible;
            if (child != null) yield return child;
        }
    }

    private static IAccessible OpenButton(IAccessible node)
    {
        if (FolderHeadings.Contains(node.get_accName(0)) && Convert.ToInt32(node.get_accRole(0)) == 41) {
            var label = node.accParent as IAccessible;
            var row = label == null ? null : label.accParent as IAccessible;
            if (row != null) foreach (var child in Children(row))
                if (Convert.ToInt32(child.get_accRole(0)) == 43 && !String.IsNullOrEmpty(child.get_accDefaultAction(0)))
                    return child;
        }
        foreach (var child in Children(node)) {
            var button = OpenButton(child);
            if (button != null) return button;
        }
        return null;
    }

    public static void Open(int pid, string path)
    {
        var before = new HashSet<IntPtr>();
        var watch = Stopwatch.StartNew();
        bool invoked = false;
        while (watch.Elapsed < TimeSpan.FromSeconds(15)) {
            if (!invoked) {
                var managers = Windows(pid, "Chrome_WidgetWin_1");
                managers.RemoveAll(window => Title(window) != "Obsidian" || !IsWindowEnabled(window));
                if (managers.Count > 1) throw new InvalidOperationException("Ambiguous vault manager.");
                foreach (var window in managers) {
                    var renderer = FindWindowEx(window, IntPtr.Zero, "Chrome_RenderWidgetHostHWND", null);
                    if (renderer == IntPtr.Zero) continue;
                    var guid = typeof(IAccessible).GUID;
                    IAccessible document;
                    if (AccessibleObjectFromWindow(renderer, 0xfffffffcu, ref guid, out document) != 0) continue;
                    var button = OpenButton(document);
                    if (button == null) continue;
                    before = new HashSet<IntPtr>(Windows(pid, "#32770"));
                    foreach (var existing in before)
                        if (FolderHeadings.Contains(Title(existing))) throw new InvalidOperationException("Folder picker already open.");
                    button.accDoDefaultAction(0);
                    invoked = true;
                    break;
                }
            } else {
                var matches = Windows(pid, "#32770");
                matches.RemoveAll(dialog => before.Contains(dialog) || !FolderHeadings.Contains(Title(dialog)));
                if (matches.Count > 1) throw new InvalidOperationException("Ambiguous folder picker.");
                if (matches.Count == 1) {
                    var dialog = matches[0];
                    var edit = GetDlgItem(dialog, 1152); // Windows common dialog edt1
                    var accept = GetDlgItem(dialog, 1); // IDOK
                    IntPtr written;
                    var check = new StringBuilder(path.Length + 1);
                    if (Class(edit) == "Edit" && Class(accept) == "Button" &&
                        SendMessageTimeout(edit, 0x000C, IntPtr.Zero, path, 2, 2000, out written) != IntPtr.Zero &&
                        written != IntPtr.Zero &&
                        SendMessageTimeout(edit, 0x000D, (IntPtr)check.Capacity, check, 2, 2000, out written) != IntPtr.Zero &&
                        check.ToString() == path && PostMessage(accept, 0x00F5, IntPtr.Zero, IntPtr.Zero)) return;
                }
            }
            Thread.Sleep(150);
        }
        throw new TimeoutException("Obsidian folder picker unavailable.");
    }
}
