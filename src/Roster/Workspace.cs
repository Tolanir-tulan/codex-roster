using System;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Input;
using System.Windows.Media;

namespace CodexAccountSwitcher
{
    public static class RosterTheme
    {
        public static readonly Brush Primary = BrandBrush(0x5A4C8C);
        public static readonly Brush Lavender = BrandBrush(0x8E7EC6);
        public static readonly Brush Mist = BrandBrush(0xE8DEF5);
        public static readonly Brush Gold = BrandBrush(0xB48257);
        public static readonly Brush Line = BrandBrush(0xD9B996);
        public static readonly Brush Outline = Line;
        public static readonly Brush Canvas = BrandBrush(0xF9F2EA);
        public static readonly Brush Surface = Mist;
        public static readonly Brush Card = BrandBrush(0xFFFBF7);
        public static readonly Brush Ink = BrandBrush(0x312644);
        public static readonly Brush Muted = BrandBrush(0x5E536C);
        public static readonly Brush Success = BrandBrush(0x14715A);
        public static readonly Brush SwitchOff = BrandBrush(0x6B7077);
        public static readonly Brush Warning = BrandBrush(0x79472F);

        private static Brush BrandBrush(int rgb)
        {
            var brush = new SolidColorBrush(Color.FromRgb((byte)(rgb >> 16), (byte)(rgb >> 8), (byte)rgb));
            brush.Freeze();
            return brush;
        }
    }

    internal enum Section { Accounts, Routing, Tasks, Desktop }

    // The selector owns the current section. Pages stay mounted, including their
    // scroll viewers, editors and selected rows. Visibility only gates UI polling.
    internal sealed class Workspace
    {
        private readonly Window window;
        private readonly ListBox navigation;
        private readonly FrameworkElement[] pages;
        private readonly Action<bool> accountsActive, tasksActive;
        private bool closed;

        internal Workspace(Window window, Action<bool> accountsActive, Action<bool> tasksActive)
        {
            this.window = window;
            this.accountsActive = accountsActive;
            this.tasksActive = tasksActive;
            navigation = (ListBox)window.FindName("Navigation");
            pages = new[] { Page("AccountsPage"), Page("RoutingSection"), Page("BridgeTaskPanel"), Page("DesktopPage") };
            navigation.SelectionChanged += delegate {
                if (navigation.SelectedIndex < 0) { navigation.SelectedIndex = 0; return; }
                for (int i = 0; i < pages.Length; i++)
                    pages[i].Visibility = i == navigation.SelectedIndex ? Visibility.Visible : Visibility.Collapsed;
                SyncActivity();
            };
            navigation.SelectedIndex = (int)Section.Accounts;
            window.PreviewKeyDown += NavigateByKey;
            window.Loaded += delegate { SyncActivity(); };
            window.StateChanged += delegate { SyncActivity(); };
            window.IsVisibleChanged += delegate { SyncActivity(); };
            window.Closed += delegate { closed = true; SyncActivity(); };
        }

        private FrameworkElement Page(string name) { return (FrameworkElement)window.FindName(name); }
        internal Section Current { get { return (Section)navigation.SelectedIndex; } }
        internal bool Active
        {
            get { return !closed && window.IsLoaded && window.IsVisible && window.WindowState != WindowState.Minimized; }
        }

        internal void SyncActivity()
        {
            accountsActive(Active && Current == Section.Accounts);
            tasksActive(Active && Current == Section.Tasks);
        }

        internal void Select(Section section)
        {
            navigation.SelectedIndex = (int)section;
            if (window.IsVisible) ((ListBoxItem)navigation.SelectedItem).Focus();
        }

        private void NavigateByKey(object sender, KeyEventArgs e)
        {
            int index = e.Key - Key.D1;
            if (Keyboard.Modifiers != ModifierKeys.Control || index < 0 || index >= pages.Length) return;
            Select((Section)index);
            e.Handled = true;
        }
    }
}
