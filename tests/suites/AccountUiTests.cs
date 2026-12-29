using System;
using System.Linq;
using System.Windows.Media;
using System.Collections.Generic;
using System.Reflection;
using System.Threading;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Input;
using System.Windows.Interop;

namespace CodexAccountSwitcher
{
    public static class AccountUiTests
    {
        private static void Check(bool condition, [System.Runtime.CompilerServices.CallerLineNumber] int line = 0)
        { if (!condition) throw new Exception("Account UI assertion failed at line " + line); }
        private static Button Button(MainView view, string name) { return (Button)view.Window.FindName(name); }
        private static void Click(MainView view, string name)
        {
            var button = Button(view, name);
            Check(button.IsEnabled);
            button.RaiseEvent(new RoutedEventArgs(System.Windows.Controls.Button.ClickEvent));
        }
        private const BindingFlags PrivateInstance = BindingFlags.Instance | BindingFlags.NonPublic;
        private static T Field<T>(MainView view, string name)
        {
            return (T)typeof(MainView).GetField(name, PrivateInstance).GetValue(view);
        }
        private static MainView RoutingStartupView()
        {
            var view = new MainView(true);
            // Demo construction already bound both settings. Simulate a cold start.
            typeof(MainView).GetField("routingData", PrivateInstance).SetValue(view, null);
            typeof(MainView).GetField("codexOptions", PrivateInstance).SetValue(view, null);
            Field<ComboBox>(view, "codexModel").ItemsSource = null;
            Field<ComboBox>(view, "codexEffort").ItemsSource = null;
            return view;
        }
        private static CodexModelResponse AstraSettings()
        {
            return new CodexModelResponse { model = "gpt-6.3-astra", reasoning_effort = "ultra", available = true,
                models = new[] { new CodexModelOption { model = "gpt-6.3-astra", efforts = new[] { "medium", "ultra" } } } };
        }
        private static void Toggle(CheckBox box)
        {
            Check(box.IsEnabled);
            typeof(CheckBox).GetMethod("OnClick", PrivateInstance).Invoke(box, null);
        }
        private static void CheckLimitSwitch(CheckBox box, bool enabled)
        {
            box.UpdateLayout();
            var state = (TextBlock)box.Template.FindName("State", box);
            var track = (Border)box.Template.FindName("Track", box);
            var thumb = (System.Windows.Shapes.Ellipse)box.Template.FindName("Thumb", box);
            Check(box.IsChecked == enabled && state.Text == (enabled ? "已開啟" : "已關閉"));
            var onBrush = box.Name == "BudgetNotifications" ? RosterTheme.Primary : RosterTheme.Success;
            var trackBrush = enabled ? onBrush : RosterTheme.SwitchOff;
            Check(track.Background == trackBrush && track.BorderBrush == trackBrush);
            Check(state.Foreground == (!box.IsEnabled ? RosterTheme.Muted : enabled ? onBrush : RosterTheme.Ink));
            Check(((SolidColorBrush)thumb.Fill).Color == Colors.White && thumb.ActualWidth == thumb.ActualHeight && thumb.ActualWidth > 0);
            Check(box.Focusable && box.IsTabStop && state.ActualWidth > 0 && state.ActualWidth >= state.DesiredSize.Width - state.Margin.Left);
            double center = thumb.TranslatePoint(new Point(thumb.ActualWidth / 2, 0), track).X;
            Check(enabled ? center > track.ActualWidth / 2 : center < track.ActualWidth / 2);
        }
        private static MainView BudgetView()
        {
            var view = new MainView(true);
            view.Window.Width = view.Window.MinWidth;
            view.Window.Height = view.Window.MinHeight;
            view.Window.ShowActivated = view.Window.ShowInTaskbar = false;
            view.Window.Opacity = 0;
            view.Window.Show();
            return view;
        }
        private static Task PollBudget(MainView view)
        {
            return (Task)typeof(MainView).GetMethod("RefreshBudget", PrivateInstance).Invoke(view, new object[] { "budget-status" });
        }
        private static CheckBox NotificationSwitch(MainView view, AccountCard card)
        {
            view.Window.UpdateLayout();
            var list = (ItemsControl)view.Window.FindName(card is AccountRow ? "AccountList" : "QuotaCards");
            var container = (FrameworkElement)list.ItemContainerGenerator.ContainerFromItem(card);
            return Descendants<CheckBox>(container).Single(b => b.Name == "BudgetNotifications" && b.IsVisible);
        }
        private static void CheckSettingsHost(MainView view, AccountCard expected)
        {
            view.Window.UpdateLayout();
            var box = Field<CheckBox>(view, "budgetLimit");
            var fallback = (Border)view.Window.FindName("SecondaryFallback");
            var list = (ItemsControl)view.Window.FindName(expected is QuotaCard ? "QuotaCards" : "AccountList");
            var host = expected == null ? (FrameworkElement)fallback : (FrameworkElement)list.ItemContainerGenerator.ContainerFromItem(expected);
            Check(fallback.IsVisible == (expected == null) && host.IsVisible);
            Check(Descendants<TextBlock>(view.Window).Count(t => t.Text == "副 Codex 文字模型") == 1);
            Check(Descendants<CheckBox>(view.Window).Single(c => c.Name == "BudgetLimit") == box);
            Check(host.IsAncestorOf(box) && host.IsAncestorOf(Field<TextBlock>(view, "budgetLimitNote")));
            Check(host.IsAncestorOf(Field<ComboBox>(view, "codexModel")) && host.IsAncestorOf(Field<ComboBox>(view, "codexEffort")));
            Check(host.IsAncestorOf(Field<TextBlock>(view, "codexModelNote")));
        }
        private static IEnumerable<Button> Buttons(DependencyObject node)
        {
            return Descendants<Button>(node);
        }
        private static IEnumerable<T> Descendants<T>(DependencyObject node) where T : DependencyObject
        {
            for (int i = 0; i < VisualTreeHelper.GetChildrenCount(node); i++)
            {
                var child = VisualTreeHelper.GetChild(node, i);
                if (child is T) yield return (T)child;
                foreach (var item in Descendants<T>(child)) yield return item;
            }
        }

        private static void EditReset(MainView view, Button entry, bool clear)
        {
            bool submitted = false;
            view.Window.Dispatcher.BeginInvoke(new Action(delegate
            {
                var dialog = view.Window.OwnedWindows.Cast<Window>().SingleOrDefault();
                if (dialog == null) return;
                try
                {
                    var fields = ((StackPanel)dialog.Content).Children.OfType<WrapPanel>().First();
                    ((TextBox)fields.Children[0]).Text = DateTime.Today.AddDays(1).ToString("yyyy-MM-dd", System.Globalization.CultureInfo.InvariantCulture);
                    ((TextBox)fields.Children[1]).Text = "13:15";
                    var submit = Buttons(dialog).Single(b => (string)b.Content == (clear ? "清除" : "儲存"));
                    if (!submit.IsEnabled) return;
                    submit.RaiseEvent(new RoutedEventArgs(System.Windows.Controls.Button.ClickEvent));
                    submitted = !dialog.IsVisible;
                }
                finally { if (dialog.IsVisible) dialog.Close(); }
            }), System.Windows.Threading.DispatcherPriority.ApplicationIdle);
            entry.RaiseEvent(new RoutedEventArgs(System.Windows.Controls.Button.ClickEvent));
            Check(submitted);
        }

        public static void Register(Action<string, Action> test)
        {
            test("Workspace navigation preserves edits, scroll and account selection without rereading settings", delegate
            {
                var view = new MainView(true);
                try
                {
                    var window = view.Window;
                    window.Width = window.MinWidth;
                    window.Height = window.MinHeight;
                    window.Opacity = 0;
                    window.ShowActivated = window.ShowInTaskbar = false;
                    window.Show();
                    int reads = 0;
                    view.RoutingRead = view.CodexModelsRead = (retry, token) => { reads++; return Task.FromResult<string>(null); };
                    view.BudgetRequest = (command, input, token) => { reads++; return Task.FromResult<string>(null); };
                    var nav = (ListBox)window.FindName("Navigation");
                    var pages = new[] { "AccountsPage", "RoutingSection", "BridgeTaskPanel", "DesktopPage" }
                        .Select(name => (Grid)window.FindName(name)).ToArray();
                    var list = (ListBox)window.FindName("AccountList");
                    var selected = list.SelectedItem;
                    var accounts = (ScrollViewer)window.FindName("AccountsScroll");
                    accounts.ScrollToBottom();
                    window.UpdateLayout();
                    double offset = accounts.VerticalOffset;
                    Check(offset > 0 && nav.Items.Count == pages.Length);
                    view.BindCodexModels(AstraSettings(), false);
                    var effort = Field<ComboBox>(view, "codexEffort");
                    effort.SelectedValue = "medium";
                    nav.SelectedItem = window.FindName("RoutingNav");
                    var rules = Field<List<RoutingRule>>(view, "routingRules");
                    var add = Field<Button>(view, "routingAdd");
                    add.RaiseEvent(new RoutedEventArgs(System.Windows.Controls.Button.ClickEvent));
                    var draft = Field<Dictionary<RoutingRule, TextBox>>(view, "percentBoxes")[rules.Last()];
                    draft.Text = "104";
                    var image = Field<ComboBox>(view, "routingImage");
                    image.SelectedIndex = 1;
                    foreach (int index in new[] { 2, 3, 0, 1, 0 })
                    {
                        nav.SelectedIndex = index;
                        window.UpdateLayout();
                        Check(view.Workspace.Current == (Section)index && pages[index].IsVisible && pages.Count(p => p.IsVisible) == 1);
                        var chosen = (ListBoxItem)nav.SelectedItem;
                        Check(chosen.IsSelected && chosen.Focusable && chosen.IsTabStop && chosen.ActualWidth > 0);
                        Check(Descendants<System.Windows.Shapes.Path>(chosen).Single().Data != null);
                        Check(ReferenceEquals(list.SelectedItem, selected));
                    }
                    Check(reads == 0 && accounts.VerticalOffset == offset && (string)effort.SelectedValue == "medium");
                    Check(image.SelectedIndex == 1 && Field<bool>(view, "codexDirty") && Field<bool>(view, "routingDirty"));
                    Check(draft.Text == "104" && Field<Dictionary<RoutingRule, TextBox>>(view, "percentBoxes")[rules.Last()] == draft);
                    view.Workspace.Select(Section.Routing);
                    Click(view, "RoutingSave");
                    window.UpdateLayout();
                    Check(draft.IsVisible && Field<TextBlock>(view, "routingStatus").Text.Contains("0 至 100"));
                    Click(view, "SecondaryLink");
                    window.UpdateLayout();
                    Check(view.Workspace.Current == Section.Accounts && effort.IsVisible && list.SelectedItem == selected);
                    Check(reads == 0);
                }
                finally { view.Window.Close(); }
            });
            test("Task polling follows visibility and serializes rapid returns, cancellations, failures and close", delegate
            {
                var reads = new List<CancellationToken>();
                var commands = new List<string>();
                var pending = new TaskCompletionSource<string>();
                var view = new MainView(true, false, (token, id) => {
                    reads.Add(token);
                    commands.Add(id);
                    return pending.Task;
                });
                bool closed = false;
                try
                {
                    var window = view.Window;
                    window.Opacity = 0;
                    window.ShowActivated = window.ShowInTaskbar = false;
                    window.Show();
                    Action flush = () => window.Dispatcher.Invoke(System.Windows.Threading.DispatcherPriority.ApplicationIdle, new Action(delegate { }));
                    flush();
                    var list = (ListBox)window.FindName("TaskList");
                    var tasks = view.Tasks;
                    var first = new BridgeTask { task_id = new string('a', 32), status = "running" };
                    var second = new BridgeTask { task_id = new string('a', 31) + "b", status = "queued" };
                    Check(reads.Count == 0 && !tasks.Scheduled);
                    view.Workspace.Select(Section.Tasks);
                    Check(reads.Count == 1 && !tasks.Scheduled && !Button(view, "TaskRefresh").IsEnabled);
                    view.Workspace.Select(Section.Accounts);
                    Check(reads[0].IsCancellationRequested);
                    view.Workspace.Select(Section.Tasks);
                    Check(reads.Count == 1);
                    var stale = pending;
                    pending = new TaskCompletionSource<string>();
                    stale.SetResult(Json.Encode(new[] { first }));
                    flush();
                    Check(reads.Count == 2 && !tasks.History.Current && list.Items.Count == 0);
                    pending.SetResult(Json.Encode(new[] { first, second }));
                    flush();
                    Check(tasks.Scheduled && list.Items.Count == 2 && tasks.History.Current);
                    list.SelectedIndex = 1;
                    var selected = list.SelectedItem;
                    Click(view, "CancelTask");
                    Check(tasks.History.Confirmation == second.task_id);
                    window.WindowState = WindowState.Minimized;
                    flush();
                    Check(!tasks.Scheduled && !tasks.History.Current && tasks.History.Confirmation == null);
                    Click(view, "CancelTask");
                    Check(commands.Count == 2 && tasks.History.Confirmation == null);
                    pending = new TaskCompletionSource<string>();
                    window.WindowState = WindowState.Normal;
                    flush();
                    Check(reads.Count == 3);
                    pending.SetResult(Json.Encode(new[] { second, first }));
                    flush();
                    Check(list.SelectedItem == selected && tasks.Scheduled);
                    pending = new TaskCompletionSource<string>();
                    Click(view, "CancelTask");
                    Check(commands.Count == 3 && tasks.History.Confirmation == second.task_id);
                    Click(view, "CancelTask");
                    Check(commands.Count == 4 && commands.Last() == second.task_id && !tasks.Scheduled);
                    pending.SetResult("invalid");
                    flush();
                    Check(tasks.Scheduled && !tasks.History.Current && list.SelectedItem == selected);
                    Check(Button(view, "CancelTask").Visibility == Visibility.Collapsed && ((TextBlock)window.FindName("TaskNotice")).Text.Contains("上次紀錄"));
                    window.Hide();
                    Check(!tasks.Scheduled);
                    pending = new TaskCompletionSource<string>();
                    window.Show();
                    flush();
                    Check(reads.Count == 5 && commands.Last() == null);
                    window.Close();
                    closed = true;
                    Check(reads.Last().IsCancellationRequested);
                    pending.SetResult("[]");
                    flush();
                    Check(!tasks.Scheduled && !tasks.History.Current && list.SelectedItem == selected);
                }
                finally { if (!closed) view.Window.Close(); }
            });
            test("Task history validates a whole snapshot and requires two presses for one live ID", delegate
            {
                var history = new TaskHistory();
                var first = new BridgeTask { task_id = new string('b', 32), status = "queued" };
                var second = new BridgeTask { task_id = new string('b', 31) + "c", status = "running" };
                history.Replace(new[] { first, second });
                var entry = history.Items[0];
                foreach (var bad in new[] { null, new[] { first, first }, new[] { second, null },
                    new[] { new BridgeTask { task_id = new string('z', 32) } }, new BridgeTask[101] })
                {
                    bool rejected = false;
                    try { history.Replace(bad); } catch (ArgumentException) { rejected = true; }
                    Check(rejected && history.Items.Count == 2 && history.Items[0] == entry);
                }
                Check(history.RequestCancel(entry) == null);
                Check(history.RequestCancel(history.Items[1]) == null);
                Check(history.RequestCancel(history.Items[1]) == second.task_id);
                Check(history.RequestCancel(entry) == null);
                first.cancel_requested = true;
                history.Replace(new[] { first, second });
                Check(history.Confirmation == null && !history.CanCancel(entry) && entry.State == "取消中");
                history.Invalidate();
                Check(history.RequestCancel(history.Items[1]) == null && history.Confirmation == null);
            });
            test("Task history leaves 100 unchanged finished entries and their bindings alone", delegate
            {
                var history = new TaskHistory();
                var batch = Enumerable.Range(0, 100).Select(i => new BridgeTask {
                    task_id = i.ToString("x32"), task_name = "專案 " + i, status = "completed", elapsed_seconds = i
                }).ToArray();
                history.Replace(batch);
                var original = history.Items.ToArray();
                var changed = new List<string>();
                int edits = 0;
                history.Items.CollectionChanged += delegate { edits++; };
                foreach (var entry in original)
                    entry.PropertyChanged += (sender, e) => changed.Add(e.PropertyName);
                history.Replace(Json.Decode<BridgeTask[]>(Json.Encode(batch)));
                Check(edits == 0 && changed.Count == 0 && history.Items.SequenceEqual(original));
                batch[99].actual_model = "luna";
                history.Replace(batch);
                Check(edits == 0 && changed.SequenceEqual(new[] { "Actual" }) && original[99].Actual.Contains("luna"));
                history.Filter("0000A", TaskFilter.All);
                Check(history.Items.Single() == original[10]);
                history.Filter("", TaskFilter.All);
                Check(history.Items.SequenceEqual(original));
            });
            test("Task search filters the current 100 locally and keeps selection, focus and cancellation tied to visible IDs", delegate
            {
                var states = new[] { "running", "queued", "failed", "timed_out", "interrupted", "cancelled" };
                var batch = Enumerable.Range(0, 100).Select(i => new BridgeTask {
                    task_id = i.ToString("x32"), task_name = "專案 " + i, provider = "Codex", agent_id = "Team-" + i % 4,
                    progress = "progress-only", status = i < states.Length ? states[i] : "completed"
                }).ToArray();
                batch[1].task_name = new string('W', 220) + " Alpha 版本";
                var reads = new List<string>();
                var view = new MainView(true, false, (token, id) => {
                    reads.Add(id);
                    return Task.FromResult(Json.Encode(batch));
                });
                try
                {
                    var window = view.Window;
                    window.Width = window.MinWidth;
                    window.Height = window.MinHeight;
                    window.Opacity = 0;
                    window.ShowActivated = window.ShowInTaskbar = false;
                    window.Show();
                    var tasks = view.Tasks;
                    var list = (ListBox)window.FindName("TaskList");
                    var search = (TextBox)window.FindName("TaskSearch");
                    var filter = (ComboBox)window.FindName("TaskFilter");
                    var summary = (TextBlock)window.FindName("TaskSummary");
                    var matches = (TextBlock)window.FindName("TaskMatches");
                    var detail = (FrameworkElement)window.FindName("TaskDetails");
                    var empty = (TextBlock)window.FindName("TaskEmpty");
                    Check(!tasks.Shortcut(Key.F, ModifierKeys.Control));
                    view.Workspace.Select(Section.Tasks);
                    window.UpdateLayout();
                    Check(list.Items.Count == 100 && summary.Text.Contains("執行中 1") && summary.Text.Contains("排隊中 1"));
                    string total = summary.Text;
                    search.Text = "專案 99";
                    window.UpdateLayout();
                    var last = (TaskEntry)list.SelectedItem;
                    Check(last.Id == batch[99].task_id);
                    Click(view, "TaskSearchClear");
                    window.UpdateLayout();
                    var card = (ListBoxItem)list.ItemContainerGenerator.ContainerFromItem(last);
                    Check(list.SelectedItem == last && card != null && card.IsVisible);
                    double top = card.TranslatePoint(new Point(), list).Y;
                    Check(top >= 0 && top + card.ActualHeight <= list.ActualHeight + 1);
                    filter.SelectedIndex = (int)TaskFilter.Abnormal;
                    Check(list.Items.Cast<TaskEntry>().Select(e => e.State).SequenceEqual(new[] { "失敗", "逾時", "已中斷" }));
                    filter.SelectedIndex = (int)TaskFilter.Cancelled;
                    Check(list.Items.Count == 1 && ((TaskEntry)list.SelectedItem).State == "已取消");
                    filter.SelectedIndex = (int)TaskFilter.Completed;
                    Check(list.Items.Count == 94);
                    filter.SelectedIndex = (int)TaskFilter.Active;
                    Check(list.Items.Count == 2);
                    list.SelectedIndex = 1;
                    var selected = (TaskEntry)list.SelectedItem;
                    search.Text = "  aLPHa ";
                    Check(list.Items.Count == 1 && list.SelectedItem == selected && selected.Title == batch[1].task_name);
                    Check(matches.Text == "符合 1 筆" && summary.Text == total);
                    Check(tasks.Shortcut(Key.F, ModifierKeys.Control) && search.SelectedText == search.Text);
                    batch[1].progress = "已排入佇列";
                    tasks.Bind(batch);
                    window.UpdateLayout();
                    Check(search.IsFocused && search.SelectedText == search.Text && Button(view, "TaskSearchClear").IsVisible);
                    Check(list.SelectedItem == selected && selected.Progress == batch[1].progress);
                    Check(tasks.Shortcut(Key.Escape, ModifierKeys.None) && search.Text == "" && list.Items.Count == 2);
                    Check(list.SelectedItem == selected && filter.SelectedIndex == (int)TaskFilter.Active);
                    Click(view, "CancelTask");
                    search.Text = "eAm-0";
                    Check(tasks.History.Confirmation == null && list.Items.Count == 1 && list.SelectedItem != selected);
                    Click(view, "CancelTask");
                    Check(tasks.History.Confirmation == batch[0].task_id && reads.Count == 1);
                    search.Text = "progress-only";
                    window.UpdateLayout();
                    Check(empty.IsVisible && empty.Text.Contains("查無") && matches.Text == "符合 0 筆" && summary.Text == total);
                    Check(list.SelectedItem == null && detail.DataContext == null && !detail.IsVisible && !Button(view, "CancelTask").IsVisible);
                    Click(view, "CancelTask");
                    Check(tasks.History.Confirmation == null && reads.Count == 1);
                    Click(view, "TaskSearchClear");
                    Check(search.Text == "" && list.Items.Count == 2 && !empty.IsVisible);
                    search.Text = "odEX";
                    list.SelectedItem = selected;
                    Click(view, "CancelTask");
                    view.Workspace.Select(Section.Accounts);
                    Check(!tasks.Shortcut(Key.Escape, ModifierKeys.None) && tasks.History.Confirmation == null);
                    view.Workspace.Select(Section.Tasks);
                    Check(search.Text == "odEX" && list.Items.Count == 2 && list.SelectedItem == selected && reads.Count == 2);
                    Click(view, "CancelTask");
                    Check(reads.Count == 2 && tasks.History.Confirmation == selected.Id);
                    batch[1].status = "completed";
                    Click(view, "TaskRefresh");
                    Check(list.Items.Count == 1 && list.SelectedItem != selected && tasks.History.Confirmation == null);
                    Check(summary.Text.Contains("排隊中 0") && reads.Count == 3);
                    Click(view, "CancelTask");
                    batch[0].provider = "Other";
                    Click(view, "TaskRefresh");
                    Check(list.Items.Count == 0 && tasks.History.Confirmation == null && empty.IsVisible);
                    batch[1].status = "queued";
                    Click(view, "TaskRefresh");
                    Check(list.Items.Count == 1 && list.SelectedItem == selected && reads.All(id => id == null));
                    Click(view, "CancelTask");
                    Check(reads.Count == 5);
                    Click(view, "CancelTask");
                    Check(reads.Count == 6 && reads.Last() == batch[1].task_id);
                }
                finally { view.Window.Close(); }
            });
            test("Dispatch roles distinguish local login, pending profiles and ambiguous or stale identities", delegate
            {
                var main = new AccountRow { Account = new Account { Id = "desktop" } };
                var other = new AccountRow { Account = new Account { Id = "worker" } };
                var saved = new[] { main, other };
                var extra = new QuotaCard { Provider = "codex", Identity = "third", Uncertain = true };
                var cards = new[] { extra };
                var roles = new AccountRoles("Worker", "Desktop");
                Check(roles.Apply(saved, cards) == main && main.Role == "副 Codex" && other.Role == "主 Codex");
                main.Account.PendingLogin = true;
                Check(roles.Apply(saved, cards) == null && main.Role == "");
                roles = new AccountRoles("worker", "WORKER");
                Check(roles.Apply(saved, cards) == null && other.Role == "主 Codex");
                roles = new AccountRoles("worker", "third");
                Check(roles.Apply(saved, cards) == null && extra.Role == "");
                extra.Uncertain = false;
                Check(roles.Apply(saved, cards) == extra && extra.Role == "副 Codex");
                extra.Disabled = true;
                Check(roles.Apply(saved, cards) == null && extra.Role == "");
            });
            test("Normal and minimum windows keep account, routing, task and desktop actions reachable", delegate
            {
                var view = new MainView(true);
                try
                {
                    var window = view.Window;
                    window.ShowInTaskbar = window.ShowActivated = false;
                    window.Opacity = 0;
                    window.Show();
                    string longText = new string('W', 220);
                    var list = (ListBox)window.FindName("AccountList");
                    var row = (AccountRow)list.SelectedItem;
                    row.Account.Label = longText;
                    row.UsageFailed(new UserError(UsageSession.SignInRequired), CancellationToken.None);
                    view.RebuildRows(list.Items.Cast<AccountRow>().Select(r => r.Account), row.Account.Id);
                    ((TextBlock)window.FindName("StatusText")).Text = longText + longText;
                    var actions = (StackPanel)window.FindName("ProgressActions");
                    actions.Visibility = Button(view, "BrowserButton").Visibility = Visibility.Visible;
                    ((Expander)window.FindName("AdvancedOptions")).IsExpanded = true;
                    var sample = new BridgeTask { task_id = new string('d', 32), task_name = longText, progress = longText, status = "queued" };
                    foreach (var size in new[] { new Size(window.Width, window.Height), new Size(window.MinWidth, window.MinHeight) })
                    {
                        window.Width = size.Width;
                        window.Height = size.Height;
                        foreach (var section in new[] { Section.Accounts, Section.Routing, Section.Tasks, Section.Desktop })
                        {
                            view.Workspace.Select(section);
                            if (section == Section.Tasks) view.Tasks.Bind(new[] { sample });
                            if (section == Section.Routing) Field<Button>(view, "routingAdd").RaiseEvent(new RoutedEventArgs(System.Windows.Controls.Button.ClickEvent));
                            window.UpdateLayout();
                            var page = (FrameworkElement)window.FindName(new[] { "AccountsPage", "RoutingSection", "BridgeTaskPanel", "DesktopPage" }[(int)section]);
                            Check(page.ActualHeight > 240 && page.IsVisible);
                            foreach (var scroll in Descendants<ScrollViewer>(page).Where(s => s.IsVisible)) Check(scroll.ScrollableWidth == 0);
                            var controls = Buttons(page).Cast<FrameworkElement>().Concat(Descendants<ComboBox>(page))
                                .Concat(Descendants<CheckBox>(page)).Concat(new[] { Button(view, "CancelButton"), Button(view, "BrowserButton"), Button(view, "OpenAppButton") });
                            foreach (var control in controls.Where(c => c.IsVisible))
                            {
                                var at = control.TranslatePoint(new Point(), window);
                                Check(control.ActualWidth > 0 && at.X >= 0 && at.X + control.ActualWidth <= window.ActualWidth + 1);
                                Check(control.ActualWidth + control.Margin.Left + control.Margin.Right + 1 >= control.DesiredSize.Width);
                            }
                            var pinned = Button(view, new[] { "SwitchButton", "RoutingSave", "CancelTask", "DesktopControlButton" }[(int)section]);
                            double y = pinned.TranslatePoint(new Point(), window).Y;
                            Check(pinned.IsVisible && y >= 38 && y + pinned.ActualHeight < window.ActualHeight);
                        }
                    }
                    view.Workspace.Select(Section.Accounts);
                    view.RebuildRows(new Account[0], null);
                    window.UpdateLayout();
                    Check(((StackPanel)window.FindName("EmptyState")).IsVisible && !Button(view, "SwitchButton").IsEnabled);
                    Check(((Border)window.FindName("SecondaryFallback")).IsVisible);
                }
                finally { view.Window.Close(); }
            });
            test("Bridge refresh retains only matching stale windows and status", delegate
            {
                Func<string, QuotaCard> ag = id => new QuotaCard { Provider = "antigravity", Agent = "agy", Identity = id,
                    Lines = new[] { new QuotaLine { Owner = "agent:agy", Pool = "gemini", Window = "weekly", Remaining = 50 } } };
                var old = ag("first");
                QuotaCard.Merge(new QuotaCard[0], new[] { old });
                var received = old.Lines[0].ReceivedAt.Value;
                var claude = new QuotaCard { Provider = "claude", Agent = "work", Note = "signed in", Lines = new QuotaLine[0] };
                var partial = ag("first");
                partial.Lines[0].Window = "five_hour";
                partial.Lines[0].Remaining = 0;
                var merged = QuotaCard.Merge(new[] { old, claude }, new[] { partial });
                Check(merged.Length == 2 && merged[1].Note.Contains("signed in") && merged[1].Uncertain);
                Check(partial.Lines.Length == 2 && partial.Lines[0].Remaining == 0 && partial.Lines[1].Stale);
                var failure = QuotaCard.Merge(merged, BridgeQuotaReader.Parse("bad"));
                Check(failure.Single(c => c.Agent == "agy").Lines.All(l => l.Stale));
                var retained = failure.Single(c => c.Agent == "agy").Lines.Single(l => l.Window == "weekly");
                Check(retained.ReceivedAt == received && retained.DisplayLabel.Contains("非即時") &&
                    retained.DisplayLabel.Contains(received.LocalDateTime.ToString("MM/dd HH:mm:ss")));
                var recovered = QuotaCard.Merge(failure, new[] { ag("first") }).Single(c => c.Agent == "agy");
                Check(!recovered.Lines.Single(l => l.Window == "weekly").Stale);
                Check(failure.Single(c => c.Agent == "work").Note.Contains("signed in"));
                var changed = ag("second");
                var disabled = ag("first");
                disabled.Disabled = true;
                var logout = ag("first");
                logout.SignedOut = true;
                foreach (var next in new[] { changed, disabled, logout })
                {
                    next.Lines = new QuotaLine[0];
                    Check(QuotaCard.Merge(new[] { old }, new[] { next }).Single().Lines.Length == 0);
                }
                var bucket = ag("first");
                bucket.Lines[0].Disabled = true;
                bucket.Lines[0].Remaining = null;
                Check(!QuotaCard.Merge(new[] { old }, new[] { bucket }).Single().Lines.Single().Known);
            });
            test("Quota overview keeps saved accounts and bridge profiles separate from switching", delegate
            {
                var view = new MainView(true);
                try
                {
                    var list = (ListBox)view.Window.FindName("AccountList");
                    var selection = list.SelectedItem;
                    view.LoadAccountWorkspace();
                    var cards = (ItemsControl)view.Window.FindName("QuotaCards");
                    Check(cards.Items.Count == 2 && list.Items.Count == 2);
                    Check(cards.Items.Cast<QuotaCard>().All(c => c.HasAction));
                    Check(list.Items.Cast<AccountRow>().Sum(r => r.Lines.Length) == 3);
                    Check(((QuotaCard)cards.Items[1]).Lines.Count(line => line.Label.Contains("Claude 與 GPT")) == 2);
                    Check(((QuotaCard)cards.Items[1]).Lines.Count(line => line.Label.Contains("Gemini")) == 2);
                    Click(view, "UsageButton");
                    view.Workspace.Select(Section.Accounts);
                    Check(ReferenceEquals(list.SelectedItem, selection));
                    Check(((Grid)view.Window.FindName("AccountsPage")).Visibility == Visibility.Visible);
                    Check(view.Window.FindName("QuotaPage") == null && view.Window.FindName("QuotaNav") == null);
                }
                finally { view.Window.Close(); }
            });
            test("Quota time buttons open a shared editor and isolate pool changes through refresh", delegate
            {
                var view = new MainView(true);
                try
                {
                    view.Window.Width = view.Window.MinWidth;
                    view.Window.ShowInTaskbar = false;
                    view.Window.Opacity = 0;
                    view.Window.Show();
                    view.LoadAccountWorkspace();
                    Click(view, "BudgetPlan");
                    var cards = (ItemsControl)view.Window.FindName("QuotaCards");
                    Func<Button[]> buttons = delegate {
                        view.Window.UpdateLayout();
                        return Buttons((Grid)view.Window.FindName("AccountsPage")).Where(b => b.DataContext is QuotaLine).ToArray();
                    };
                    var entries = buttons();
                    Check(entries.Length == 7 && entries.All(b => b.IsEnabled && b.ActualWidth >= b.DesiredSize.Width - b.Margin.Left));
                    Func<Button> gemini = () => buttons().Single(b => ((QuotaLine)b.DataContext).Pool == "gemini"
                        && ((QuotaLine)b.DataContext).Window == "five_hour");
                    EditReset(view, gemini(), false);
                    Click(view, "UsageButton");
                    Check(gemini().Content.ToString().StartsWith("手動") && ((QuotaLine)gemini().DataContext).Remaining == 86.3);
                    Check(buttons().Count(b => b.Content.ToString().StartsWith("手動")) == 2);
                    EditReset(view, gemini(), true);
                    Check(gemini().Content.ToString().StartsWith("系統"));
                    var panel = (StackPanel)view.Window.FindName("BudgetEditors");
                    EditReset(view, Buttons(panel).Last(), true);
                    Check(buttons().All(b => !b.Content.ToString().StartsWith("手動")));
                    EditReset(view, buttons().First(), false);
                    Check(buttons().First().Content.ToString().StartsWith("手動"));
                    Check(Buttons(panel).All(b => b.Content.ToString().StartsWith("系統")));
                }
                finally { view.Window.Close(); }
            });
            test("Weekly reset editor uses local dates and opens both demo accounts", delegate
            {
                var view = new MainView(true);
                try
                {
                    view.LoadAccountWorkspace();
                    Click(view, "BudgetPlan");
                    Check(((StackPanel)view.Window.FindName("BudgetEditors")).Children.Count == 2);
                    DateTimeOffset reset;
                    var tomorrow = DateTime.Today.AddDays(1);
                    Check(MainView.TryBudgetTime(tomorrow.ToString("yyyy-MM-dd", System.Globalization.CultureInfo.InvariantCulture), "13:15", out reset));
                    Check(reset.LocalDateTime == tomorrow.AddHours(13).AddMinutes(15));
                    Check(!MainView.TryBudgetTime("2026-02-30", "24:01", out reset));
                    Check(!MainView.TryBudgetTime("2000-01-01", "12:00", out reset));
                    Click(view, "BudgetPlan");
                    Check(((StackPanel)view.Window.FindName("BudgetPanel")).Visibility == Visibility.Collapsed);
                }
                finally { view.Window.Close(); }
            });
            test("The accounts page loads routing on entry and keeps rule drafts across in-page navigation", delegate
            {
                var view = new MainView(true);
                try
                {
                    Check(view.Workspace.Current == Section.Accounts);
                    Check(((Grid)view.Window.FindName("RoutingSection")).Visibility == Visibility.Collapsed);
                    Check(view.Window.FindName("QuotaPage") == null && view.Window.FindName("QuotaNav") == null);
                    view.Workspace.Select(Section.Routing);
                    var flags = BindingFlags.Instance | BindingFlags.NonPublic;
                    var rules = (System.Collections.Generic.List<RoutingRule>)typeof(MainView).GetField("routingRules", flags).GetValue(view);
                    var add = (Button)typeof(MainView).GetField("routingAdd", flags).GetValue(view);
                    var save = (Button)typeof(MainView).GetField("routingSave", flags).GetValue(view);
                    var image = (ComboBox)typeof(MainView).GetField("routingImage", flags).GetValue(view);
                    Check(image.Items.Count == 2 && rules.Count == 1);
                    Check((string)image.SelectedValue == "primary:image" && image.SelectedItem.ToString() == "GPT Image (GPT)");
                    image.SelectedValue = "antigravity:image";
                    Check(image.SelectedIndex == 1 && image.SelectedItem.ToString() == "Nano (Gemini)");
                    var secondary = new RoutingOption { Id = "codex-secondary:image", Name = "副 Codex 內建生圖", Available = true };
                    Check(secondary.ToString() == "GPT Image (GPT)（副帳號）");
                    secondary.Available = false;
                    Check(secondary.ToString() == "GPT Image (GPT)（副帳號）（不可用）");
                    add.RaiseEvent(new RoutedEventArgs(System.Windows.Controls.Button.ClickEvent));
                    Check(rules.Count == 2 && rules[1].Source == "antigravity:gpt");
                    save.RaiseEvent(new RoutedEventArgs(System.Windows.Controls.Button.ClickEvent));
                    Check(((TextBlock)typeof(MainView).GetField("routingStatus", flags).GetValue(view)).Text.Contains("未寫入"));
                    view.Workspace.Select(Section.Accounts);
                    Click(view, "ProfileRolesButton");
                    Check(rules.Count == 2 && (string)image.SelectedValue == "antigravity:image");
                    Check(((Grid)view.Window.FindName("RoutingSection")).Visibility == Visibility.Visible);
                    view.Workspace.Select(Section.Accounts);
                    Check(((Grid)view.Window.FindName("RoutingSection")).Visibility == Visibility.Collapsed);
                }
                finally { view.Window.Close(); }
            });
            test("Startup retries only the missing routing read and enables save on recovery", delegate
            {
                var view = RoutingStartupView();
                try
                {
                    int reads = 0, budgets = 0;
                    var success = view.RoutingRead;
                    var delay = new TaskCompletionSource<bool>();
                    view.RoutingRead = (retry, token) => ++reads == 1 ? Task.FromResult<string>(null) : success(retry, token);
                    view.RoutingRetryDelay = token => delay.Task;
                    view.BudgetRequest = (command, input, token) => {
                        budgets++;
                        return Task.FromResult(Json.Encode(new { Ok = true, Enabled = true, Error = "" }));
                    };
                    view.LoadAccountWorkspace(startup: true);
                    var status = Field<TextBlock>(view, "routingStatus");
                    var models = Field<CodexModelResponse>(view, "codexOptions");
                    Check(reads == 1 && status.Text.Contains("重試") && !Button(view, "RoutingSave").IsEnabled);
                    Check(Field<CheckBox>(view, "budgetLimit").IsEnabled);
                    delay.SetResult(true);
                    view.Window.Dispatcher.Invoke(System.Windows.Threading.DispatcherPriority.ApplicationIdle, new Action(delegate { }));
                    Check(reads == 2 && budgets == 1 && Field<CodexModelResponse>(view, "codexOptions") == models);
                    Check(Button(view, "RoutingSave").IsEnabled && !status.Text.Contains("重試"));
                }
                finally { view.Window.Close(); }
            });
            test("Startup retries only missing model settings and restores Astra and Ultra", delegate
            {
                var view = RoutingStartupView();
                try
                {
                    int reads = 0, delays = 0;
                    var routing = view.RoutingRead;
                    var attempts = new List<bool>();
                    view.RoutingRead = (retry, token) => { reads++; return routing(retry, token); };
                    view.CodexModelsRead = (retry, token) => {
                        attempts.Add(retry);
                        return Task.FromResult(retry ? Json.Encode(AstraSettings()) : null);
                    };
                    view.RoutingRetryDelay = token => Task.FromResult(++delays);
                    view.LoadAccountWorkspace(startup: true);
                    Check(reads == 1 && delays == 1 && attempts.SequenceEqual(new[] { false, true }));
                    Check((string)Field<ComboBox>(view, "codexModel").SelectedValue == "gpt-6.3-astra");
                    var effort = Field<ComboBox>(view, "codexEffort");
                    Check(effort.IsEnabled && (string)effort.SelectedValue == "ultra" && !Field<bool>(view, "codexDirty"));
                    Check(Button(view, "RoutingSave").IsEnabled && !Field<TextBlock>(view, "codexModelNote").Text.Contains("重試"));
                }
                finally { view.Window.Close(); }
            });
            test("Startup shares one delay for missing routing and malformed models and retries both in parallel", delegate
            {
                var view = RoutingStartupView();
                try
                {
                    int reads = 0, models = 0, delays = 0, budgets = 0;
                    var routing = view.RoutingRead;
                    var pending = new TaskCompletionSource<string>();
                    view.RoutingRead = (retry, token) => { reads++; return retry ? routing(retry, token) : Task.FromResult("{}"); };
                    view.CodexModelsRead = (retry, token) => { models++; return retry ? pending.Task : Task.FromResult("{"); };
                    view.BudgetRequest = (command, input, token) => {
                        budgets++;
                        return Task.FromResult(Json.Encode(new { Ok = true, Enabled = true, Error = "" }));
                    };
                    view.RoutingRetryDelay = token => Task.FromResult(++delays);
                    view.LoadAccountWorkspace(startup: true);
                    Check(reads == 2 && models == 2 && delays == 1 && budgets == 1 && !Button(view, "RoutingSave").IsEnabled);
                    pending.SetResult(Json.Encode(AstraSettings()));
                    view.Window.Dispatcher.Invoke(System.Windows.Threading.DispatcherPriority.ApplicationIdle, new Action(delegate { }));
                    Check(Button(view, "RoutingSave").IsEnabled && (string)Field<ComboBox>(view, "codexEffort").SelectedValue == "ultra");
                    Check(reads == 2 && models == 2 && delays == 1 && budgets == 1);
                }
                finally { view.Window.Close(); }
            });
            test("Startup caps incomplete models at two without inventing Automatic and manual refresh reads once", delegate
            {
                var view = RoutingStartupView();
                try
                {
                    int reads = 0, delays = 0;
                    var incomplete = AstraSettings();
                    incomplete.reasoning_effort = null;
                    view.CodexModelsRead = (retry, token) => Task.FromResult(++reads == 1 ? Json.Encode(incomplete) : "{}");
                    view.RoutingRetryDelay = token => Task.FromResult(++delays);
                    view.LoadAccountWorkspace(startup: true);
                    Check(reads == 2 && delays == 1 && Button(view, "RoutingSave").IsEnabled);
                    Check(Field<ComboBox>(view, "codexModel").SelectedItem == null && Field<ComboBox>(view, "codexEffort").SelectedItem == null);
                    Check(!Field<Grid>(view, "codexFields").IsEnabled && Field<TextBlock>(view, "codexModelNote").Text.Contains("重新整理"));
                    Click(view, "RoutingRefresh");
                    Check(reads == 3 && delays == 1 && !Field<bool>(view, "codexDirty"));
                    view.CodexModelsRead = (retry, token) => Task.FromResult(Json.Encode(AstraSettings()));
                    Click(view, "RoutingRefresh");
                    Check(Field<ComboBox>(view, "codexEffort").IsEnabled && (string)Field<ComboBox>(view, "codexEffort").SelectedValue == "ultra");
                }
                finally { view.Window.Close(); }
            });
            test("Startup preserves explicit model unavailability without retrying", delegate
            {
                var view = RoutingStartupView();
                try
                {
                    int reads = 0, delays = 0;
                    var offline = AstraSettings();
                    offline.available = false;
                    offline.models = new CodexModelOption[0];
                    offline.reason = "目前無法確認副 Codex 的模型清單";
                    view.CodexModelsRead = (retry, token) => { reads++; return Task.FromResult(Json.Encode(offline)); };
                    view.RoutingRetryDelay = token => Task.FromResult(++delays);
                    view.LoadAccountWorkspace(startup: true);
                    Check(reads == 1 && delays == 0 && Field<TextBlock>(view, "codexModelNote").Text.Contains(offline.reason));
                    Check((string)Field<ComboBox>(view, "codexModel").SelectedValue == offline.model);
                    Check((string)Field<ComboBox>(view, "codexEffort").SelectedValue == offline.reasoning_effort);
                }
                finally { view.Window.Close(); }
            });
            test("Missing model inventory preserves the last valid selection and unsaved effort", delegate
            {
                var view = RoutingStartupView();
                try
                {
                    var settings = AstraSettings();
                    view.BindCodexModels(settings, false);
                    var invalid = AstraSettings();
                    invalid.models[0].efforts = null;
                    int reads = 0;
                    view.CodexModelsRead = (retry, token) => { reads++; return Task.FromResult(Json.Encode(invalid)); };
                    view.RoutingRetryDelay = token => Task.FromResult(0);
                    view.LoadAccountWorkspace(startup: true);
                    var effort = Field<ComboBox>(view, "codexEffort");
                    Check(reads == 2 && Field<CodexModelResponse>(view, "codexOptions") == settings && (string)effort.SelectedValue == "ultra");
                    effort.SelectedValue = "medium";
                    Click(view, "RoutingRefresh");
                    Check(reads == 3 && Field<CodexModelResponse>(view, "codexOptions") == settings);
                    Check((string)effort.SelectedValue == "medium" && Field<bool>(view, "codexDirty"));
                    Check(Field<TextBlock>(view, "codexModelNote").Text.Contains("重新整理"));
                }
                finally { view.Window.Close(); }
            });
            test("Startup caps unusable routing replies at two and manual refresh stays single-shot", delegate
            {
                var view = RoutingStartupView();
                try
                {
                    int reads = 0, delays = 0;
                    var success = view.RoutingRead;
                    view.RoutingRead = (retry, token) => Task.FromResult(++reads == 1 ? "{" : "{}");
                    view.RoutingRetryDelay = token => Task.FromResult(++delays);
                    view.LoadAccountWorkspace(startup: true);
                    Check(reads == 2 && delays == 1 && !Button(view, "RoutingSave").IsEnabled);
                    Check(Field<TextBlock>(view, "routingStatus").Text.Contains("重新整理"));
                    Click(view, "RoutingRefresh");
                    Check(reads == 3 && delays == 1 && !Button(view, "RoutingSave").IsEnabled);
                    Check(Field<TextBlock>(view, "routingStatus").Text.Contains("確認 AI Bridge 已安裝"));
                    view.RoutingRead = success;
                    Click(view, "RoutingRefresh");
                    Check(Button(view, "RoutingSave").IsEnabled);
                }
                finally { view.Window.Close(); }
            });
            test("Startup preserves an explicit routing error without retrying", delegate
            {
                var view = RoutingStartupView();
                try
                {
                    int reads = 0;
                    view.RoutingRead = (retry, token) => { reads++; return Task.FromResult(Json.Encode(new { Error = "設定無效" })); };
                    view.LoadAccountWorkspace(startup: true);
                    Check(reads == 1 && Field<TextBlock>(view, "routingStatus").Text == "設定無效");
                }
                finally { view.Window.Close(); }
            });
            test("Closing during the startup routing delay cancels the retry", delegate
            {
                var view = RoutingStartupView();
                int reads = 0, models = 0;
                var delay = new TaskCompletionSource<bool>();
                CancellationToken lifetime = CancellationToken.None;
                view.RoutingRead = (retry, token) => { reads++; return Task.FromResult<string>(null); };
                view.CodexModelsRead = (retry, token) => { models++; return Task.FromResult<string>(null); };
                view.RoutingRetryDelay = token => { lifetime = token; return delay.Task; };
                view.LoadAccountWorkspace(startup: true);
                view.Window.Close();
                delay.SetResult(true);
                view.Window.Dispatcher.Invoke(System.Windows.Threading.DispatcherPriority.ApplicationIdle, new Action(delegate { }));
                Check(lifetime.IsCancellationRequested && reads == 1 && models == 1 && !Field<bool>(view, "routingBusy"));
            });
            test("Closing during the startup model retry cancels both attempts and ignores a late reply", delegate
            {
                var view = RoutingStartupView();
                var tokens = new List<CancellationToken>();
                var pending = new TaskCompletionSource<string>();
                view.CodexModelsRead = (retry, token) => {
                    tokens.Add(token);
                    return retry ? pending.Task : Task.FromResult<string>(null);
                };
                view.RoutingRetryDelay = token => Task.FromResult(0);
                view.LoadAccountWorkspace(startup: true);
                view.Window.Close();
                pending.SetResult(Json.Encode(AstraSettings()));
                view.Window.Dispatcher.Invoke(System.Windows.Threading.DispatcherPriority.ApplicationIdle, new Action(delegate { }));
                Check(tokens.Count == 2 && tokens.All(t => t.IsCancellationRequested));
                Check(!Field<bool>(view, "routingBusy") && Field<CodexModelResponse>(view, "codexOptions") == null);
            });
            test("A newer refresh during the startup routing delay replaces the retry", delegate
            {
                var view = RoutingStartupView();
                try
                {
                    int reads = 0, delays = 0, models = 0, retries = 0;
                    view.RoutingRead = (retry, token) => { reads++; if (retry) retries++; return Task.FromResult<string>(null); };
                    view.CodexModelsRead = (retry, token) => { models++; if (retry) retries++; return Task.FromResult<string>(null); };
                    view.RoutingRetryDelay = token => { view.LoadAccountWorkspace(); return Task.FromResult(++delays); };
                    view.LoadAccountWorkspace(startup: true);
                    Check(reads == 2 && models == 2 && delays == 1 && retries == 0 && !Field<bool>(view, "routingRefreshPending"));
                }
                finally { view.Window.Close(); }
            });
            test("One secondary editor follows saved role IDs through reorder, account replacement, drafts and missing roles", delegate
            {
                var view = new MainView(true);
                try
                {
                    view.Window.ShowInTaskbar = view.Window.ShowActivated = false;
                    view.Window.Opacity = 0;
                    view.Window.Show();
                    var list = (ListBox)view.Window.FindName("AccountList");
                    var primary = (AccountRow)list.Items[0];
                    var secondary = (AccountRow)list.Items[1];
                    CheckSettingsHost(view, secondary);
                    Click(view, "MoveUpButton");
                    Check(secondary.Priority == 1);
                    CheckSettingsHost(view, secondary);
                    Click(view, "UsageButton");
                    Click(view, "RoutingRefresh");
                    CheckSettingsHost(view, secondary);
                    var replacement = Account.Parse(SelfTests.Auth("work", "workspace-team", "work@example.com", "business", "rotated"));
                    var third = Account.Parse(SelfTests.Auth("third", "workspace-team", "work@example.com", "business", "third"));
                    view.RebuildRows(new[] { third, primary.Account, replacement }, primary.Account.Id);
                    var rotated = (AccountRow)list.Items[2];
                    Check(rotated != secondary && rotated.Account.Id == secondary.Account.Id);
                    CheckSettingsHost(view, rotated);
                    Field<ComboBox>(view, "routingSecondary").SelectedValue = third.Id;
                    Click(view, "RoutingRefresh");
                    Check((string)Field<ComboBox>(view, "routingSecondary").SelectedValue == third.Id);
                    CheckSettingsHost(view, rotated);
                    var data = Field<RoutingResponse>(view, "routingData");
                    Check(String.IsNullOrEmpty(data.Settings.SecondaryProfile));
                    data.Settings.SecondaryProfile = third.Id;
                    var bind = typeof(MainView).GetMethod("BindRouting", PrivateInstance);
                    bind.Invoke(view, new object[] { data, false });
                    CheckSettingsHost(view, (AccountRow)list.Items[0]);
                    third.PendingLogin = true;
                    view.RebuildRows(new[] { third, primary.Account, replacement }, primary.Account.Id);
                    CheckSettingsHost(view, null);
                    data.Settings.SecondaryProfile = primary.Account.Id;
                    bind.Invoke(view, new object[] { data, false });
                    CheckSettingsHost(view, null);
                    data.Settings.SecondaryProfile = "";
                    bind.Invoke(view, new object[] { data, false });
                    CheckSettingsHost(view, rotated);
                    third.PendingLogin = false;
                    var role = new BudgetAccount { Day = "today", Role = "secondary", Account = third.Id, LimitEnabled = false };
                    view.BudgetRequest = (command, input, token) => Task.FromResult(Json.Encode(new { Day = "today", Accounts = new[] {
                        new BudgetAccount { Day = "today", Role = "primary", Account = primary.Account.Id }, role } }));
                    Click(view, "UsageButton");
                    CheckSettingsHost(view, (AccountRow)list.Items[0]);
                    CheckLimitSwitch(Field<CheckBox>(view, "budgetLimit"), false);
                    role.Account = primary.Account.Id;
                    Click(view, "UsageButton");
                    CheckSettingsHost(view, null);
                    role.Account = replacement.Id;
                    Click(view, "UsageButton");
                    CheckSettingsHost(view, rotated);
                    view.RebuildRows(new[] { primary.Account }, primary.Account.Id);
                    CheckSettingsHost(view, null);
                    var extra = new QuotaCard { Provider = "codex", Identity = replacement.Id, Lines = new QuotaLine[0] };
                    var wrong = new QuotaCard { Provider = "codex", Agent = "codex-secondary", Identity = primary.Account.Id, Lines = new QuotaLine[0] };
                    view.UpdateQuotaPage(true, token => Task.FromResult(new[] { wrong, extra })).GetAwaiter().GetResult();
                    CheckSettingsHost(view, extra);
                    view.RebuildRows(new[] { replacement, primary.Account }, primary.Account.Id);
                    CheckSettingsHost(view, (AccountRow)list.Items[0]);
                    extra.SignedOut = true;
                    view.RebuildRows(new Account[0], null);
                    CheckSettingsHost(view, null);
                }
                finally { view.Window.Close(); }
            });
            test("The embedded switch and model fields work without changing accounts at minimum window size", delegate
            {
                var view = new MainView(true);
                try
                {
                    view.Window.Width = view.Window.MinWidth;
                    view.Window.Height = view.Window.MinHeight;
                    view.Window.ShowInTaskbar = view.Window.ShowActivated = false;
                    view.Window.Opacity = 0;
                    view.Window.Show();
                    var list = (ListBox)view.Window.FindName("AccountList");
                    list.SelectedIndex = 0;
                    var selected = list.SelectedItem;
                    var current = Field<Account>(view, "current");
                    var accounts = Field<BudgetAccount[]>(view, "budgetAccounts");
                    foreach (var account in accounts) account.Day = "today";
                    bool saved = true, fail = false;
                    view.BudgetRequest = (command, input, token) => {
                        if (command == "budget-status") return Task.FromResult(Json.Encode(new { Day = "today",
                            Accounts = accounts.Select(a => new { a.Account, a.Role, a.Day, LimitEnabled = saved }).ToArray() }));
                        if (fail) return Task.FromResult<string>(null);
                        if (input != "{}") saved = (bool)Json.Object(input)["Enabled"];
                        return Task.FromResult(Json.Encode(new { Ok = true, Enabled = saved, Error = "" }));
                    };
                    Click(view, "RoutingRefresh");
                    var scroll = (ScrollViewer)view.Window.FindName("AccountsScroll");
                    var box = Field<CheckBox>(view, "budgetLimit");
                    var editor = Field<Border>(view, "secondarySettings");
                    editor.BringIntoView();
                    view.Window.UpdateLayout();
                    double y = editor.TranslatePoint(new Point(), scroll).Y;
                    Check(scroll.VerticalOffset > 0 && scroll.ScrollableWidth == 0 && y >= -1 && y + editor.ActualHeight <= scroll.ViewportHeight + 1);
                    CheckLimitSwitch(box, true);
                    var title = Descendants<TextBlock>(editor).Single(t => t.Text == "副 Codex 文字模型");
                    var press = new MouseButtonEventArgs(Mouse.PrimaryDevice, 0, MouseButton.Left) { RoutedEvent = Mouse.MouseDownEvent };
                    title.RaiseEvent(press);
                    Check(press.Handled && list.SelectedItem == selected);
                    foreach (var keyEvent in new[] { Keyboard.KeyDownEvent, Keyboard.KeyUpEvent })
                        box.RaiseEvent(new KeyEventArgs(Keyboard.PrimaryDevice, PresentationSource.FromVisual(box), 0, Key.Space) { RoutedEvent = keyEvent });
                    Check(!saved && box.IsEnabled);
                    CheckLimitSwitch(box, false);
                    fail = true;
                    Toggle(box);
                    CheckLimitSwitch(box, false);
                    Check(Field<TextBlock>(view, "budgetLimitNote").Text.Contains("無法確認"));
                    fail = false;
                    Toggle(box);
                    CheckLimitSwitch(box, true);
                    view.BindCodexModels(new CodexModelResponse { available = true, model = "automatic", reasoning_effort = "automatic",
                        models = new[] { new CodexModelOption { model = "demo", efforts = new[] { "low" } } } }, false);
                    var model = Field<ComboBox>(view, "codexModel");
                    var effort = Field<ComboBox>(view, "codexEffort");
                    model.SelectedValue = "demo";
                    effort.SelectedValue = "low";
                    Check(model.IsEnabled && effort.IsEnabled && Field<bool>(view, "codexDirty"));
                    Buttons(editor).Single().RaiseEvent(new RoutedEventArgs(System.Windows.Controls.Button.ClickEvent));
                    view.Window.UpdateLayout();
                    var section = (Grid)view.Window.FindName("RoutingSection");
                    Check(section.IsVisible && !scroll.IsVisible && view.Workspace.Current == Section.Routing);
                    Check(list.SelectedItem == selected && Field<Account>(view, "current") == current);
                    view.Workspace.Select(Section.Accounts);
                    view.Window.UpdateLayout();
                    double previous = scroll.VerticalOffset;
                    Click(view, "ProfileRolesButton");
                    view.Window.UpdateLayout();
                    var routing = (ScrollViewer)view.Window.FindName("RoutingScroll");
                    Check(routing.VerticalOffset == 0 && section.IsVisible);
                    routing.ScrollToBottom();
                    view.Window.UpdateLayout();
                    Check(routing.VerticalOffset == routing.ScrollableHeight && Button(view, "RoutingSave").IsVisible);
                    view.Workspace.Select(Section.Tasks);
                    view.Window.UpdateLayout();
                    Check(((Grid)view.Window.FindName("BridgeTaskPanel")).IsVisible && !section.IsVisible);
                    view.Workspace.Select(Section.Accounts);
                    view.Window.UpdateLayout();
                    Check(scroll.VerticalOffset == previous && (string)effort.SelectedValue == "low" && list.SelectedItem == selected);
                }
                finally { view.Window.Close(); }
            });
            test("Budget acknowledgement closes before Bridge replies and rejects duplicate clicks and stale refreshes", delegate
            {
                var view = BudgetView();
                try
                {
                    var accounts = Field<BudgetAccount[]>(view, "budgetAccounts");
                    var first = accounts[0];
                    first.Day = "today"; first.Warn = true; first.WarningRevision = 0;
                    first.Remaining = 71; first.Days = 7; first.Threshold = 84;
                    Func<string> snapshot = () => Json.Encode(new { Day = first.Day, Accounts = accounts });
                    var pending = new TaskCompletionSource<string>();
                    var stale = new TaskCompletionSource<string>();
                    var writes = new List<string>();
                    bool delay = false;
                    view.BudgetRequest = (command, input, token) => {
                        if (command == "budget-status") return delay ? stale.Task : Task.FromResult(snapshot());
                        writes.Add(command + " " + input);
                        return pending.Task;
                    };
                    PollBudget(view).GetAwaiter().GetResult();
                    var dialog = view.Window.OwnedWindows.Cast<Window>().Single();
                    dialog.UpdateLayout();
                    Check(dialog.Title == "每日預算提醒" && Descendants<TextBlock>(dialog).Any(t => t.Text.Contains("84%") && t.Text.Contains("主帳號可繼續使用")));
                    var confirm = Buttons(dialog).Single(b => (string)b.Content == "我知道了");
                    first.EffectiveReset = "2027-01-05T00:00:01Z";
                    PollBudget(view).GetAwaiter().GetResult();
                    Check(dialog.IsVisible && view.Window.OwnedWindows.Count == 1);
                    delay = true;
                    var refresh = PollBudget(view);
                    Check(!refresh.IsCompleted);
                    confirm.RaiseEvent(new RoutedEventArgs(System.Windows.Controls.Button.ClickEvent));
                    Check(!dialog.IsVisible && view.Window.OwnedWindows.Count == 0 && !pending.Task.IsCompleted);
                    confirm.RaiseEvent(new RoutedEventArgs(System.Windows.Controls.Button.ClickEvent));
                    Check(writes.Single() == "budget-ack " + Json.Encode(new { first.Account, first.Day, first.Role, first.WarningRevision }));
                    delay = false;
                    stale.SetResult(snapshot());
                    view.Window.Dispatcher.Invoke(System.Windows.Threading.DispatcherPriority.ApplicationIdle, new Action(delegate { }));
                    Check(refresh.IsCompleted && view.Window.OwnedWindows.Count == 0);
                    first.WarningRevision++;
                    PollBudget(view).GetAwaiter().GetResult();
                    var replacement = view.Window.OwnedWindows.Cast<Window>().Single();
                    pending.SetResult("{\"Ok\":true}");
                    view.Window.Dispatcher.Invoke(System.Windows.Threading.DispatcherPriority.ApplicationIdle, new Action(delegate { }));
                    Check(replacement.IsVisible && writes.Count == 1);
                    replacement.Close(); // Title bar X
                    PollBudget(view).GetAwaiter().GetResult();
                    Check(writes.Count == 2 && view.Window.OwnedWindows.Count == 0);
                    first.Day = "tomorrow";
                    PollBudget(view).GetAwaiter().GetResult();
                    Check(view.Window.OwnedWindows.Count == 1);
                    view.Window.Close();
                    Check(writes.Count == 2);
                }
                finally { if (view.Window.IsVisible) view.Window.Close(); }
            });
            test("Budget acknowledgement failure remains dismissed and allows other accounts and revised legacy warnings", delegate
            {
                var view = BudgetView();
                try
                {
                    var accounts = Field<BudgetAccount[]>(view, "budgetAccounts");
                    foreach (var account in accounts) { account.Day = "today"; account.Warn = true; }
                    var writes = new List<string>();
                    view.BudgetRequest = (command, input, token) => {
                        if (command == "budget-status") return Task.FromResult(Json.Encode(new { Day = "today", Accounts = accounts }));
                        writes.Add(Json.Str(Json.Object(input), "Account"));
                        if (writes.Count == 1) throw new InvalidOperationException();
                        return Task.FromResult<string>(null);
                    };
                    PollBudget(view).GetAwaiter().GetResult();
                    var dialog = view.Window.OwnedWindows.Cast<Window>().Single();
                    dialog.UpdateLayout();
                    var confirm = Buttons(dialog).Single(b => (string)b.Content == "我知道了");
                    // Re-enter during Closing, before Closed can start the failed write.
                    dialog.Closing += delegate { PollBudget(view).GetAwaiter().GetResult(); };
                    typeof(Button).GetMethod("OnClick", PrivateInstance).Invoke(confirm, null);
                    view.Window.Dispatcher.Invoke(System.Windows.Threading.DispatcherPriority.ApplicationIdle, new Action(delegate { }));
                    Check(!dialog.IsVisible && Field<BudgetAccount>(view, "budgetDialogAccount").Account == accounts[1].Account);
                    view.Window.OwnedWindows.Cast<Window>().Single().Close();
                    PollBudget(view).GetAwaiter().GetResult();
                    Check(writes.SequenceEqual(accounts.Select(a => a.Account)) && view.Window.OwnedWindows.Count == 0);
                    accounts[0].EffectiveReset = "2027-01-05T08:00:00Z";
                    PollBudget(view).GetAwaiter().GetResult();
                    Check(view.Window.OwnedWindows.Count == 1);
                    accounts[0].Warn = false;
                    PollBudget(view).GetAwaiter().GetResult();
                    Check(view.Window.OwnedWindows.Count == 0 && writes.Count == 2);
                }
                finally { view.Window.Close(); }
            });
            test("Budget notification switches follow Codex identities without changing limits, usage or selection", delegate
            {
                Check(Json.Decode<VaultData>("{\"Version\":1,\"Accounts\":[]}").MutedBudgetAccounts.Count == 0);
                var view = BudgetView();
                try
                {
                    var list = (ListBox)view.Window.FindName("AccountList");
                    var first = (AccountRow)list.Items[0];
                    var second = (AccountRow)list.Items[1];
                    var usage = first.Usage;
                    var selection = list.SelectedItem;
                    var box = NotificationSwitch(view, first);
                    Check((string)box.Content == "提示通知" && System.Windows.Automation.AutomationProperties.GetHelpText(box).Contains("每日預算"));
                    CheckLimitSwitch(box, true);
                    Check(Descendants<CheckBox>(view.Window).Count(b => b.IsVisible && b.Name == "BudgetNotifications") == 2);
                    Check(((ScrollViewer)view.Window.FindName("AccountsScroll")).ScrollableWidth == 0);
                    var accounts = Field<BudgetAccount[]>(view, "budgetAccounts");
                    foreach (var account in accounts) { account.Day = "today"; account.Warn = true; }
                    accounts[1].Paused = true;
                    int writes = 0;
                    view.BudgetRequest = (command, input, token) => {
                        if (command != "budget-status") writes++;
                        return Task.FromResult(Json.Encode(new { Day = "today", Accounts = accounts }));
                    };
                    PollBudget(view).GetAwaiter().GetResult();
                    var dialog = view.Window.OwnedWindows.Cast<Window>().Single();
                    foreach (var keyEvent in new[] { Keyboard.KeyDownEvent, Keyboard.KeyUpEvent })
                        box.RaiseEvent(new KeyEventArgs(Keyboard.PrimaryDevice, PresentationSource.FromVisual(box), 0, Key.Space) { RoutedEvent = keyEvent });
                    CheckLimitSwitch(box, false);
                    CheckLimitSwitch(NotificationSwitch(view, second), true);
                    Check(!dialog.IsVisible && Field<BudgetAccount>(view, "budgetDialogAccount").Account == second.Account.Id);
                    var saved = Json.Decode<VaultData>(Json.Encode(Field<VaultData>(view, "demoNotificationSettings")));
                    Check(saved.MutedBudgetAccounts.Single() == first.Account.Id);
                    Toggle(NotificationSwitch(view, second));
                    PollBudget(view).GetAwaiter().GetResult();
                    Check(writes == 0 && view.Window.OwnedWindows.Count == 0 && list.SelectedItem == selection && first.Usage == usage);
                    Check(Field<CheckBox>(view, "budgetLimit").IsChecked == true && Button(view, "BudgetAllow").IsVisible);
                    Check(Field<BudgetAccount[]>(view, "budgetAccounts")[1].SecondaryPaused);
                    Toggle(NotificationSwitch(view, second));
                    Check(view.Window.OwnedWindows.Count == 1 && writes == 0);
                    var rotated = Account.Parse(SelfTests.Auth("personal", "workspace-personal", "new@example.com", "plus", "rotated"));
                    view.RebuildRows(new[] { second.Account, rotated }, second.Account.Id);
                    CheckLimitSwitch(NotificationSwitch(view, (AccountRow)list.Items[1]), false);
                    view.RebuildRows(new[] { second.Account }, second.Account.Id);
                    var extra = new QuotaCard { Provider = "codex", Identity = new string('B', 64), Lines = new QuotaLine[0] };
                    var alias = new QuotaCard { Provider = "codex", Identity = extra.Identity, Lines = new QuotaLine[0] };
                    view.UpdateQuotaPage(true, token => Task.FromResult(new[] { extra, alias })).GetAwaiter().GetResult();
                    var other = ((ItemsControl)view.Window.FindName("QuotaCards")).Items.Cast<QuotaCard>().Single(c => c.Identity == rotated.Id);
                    CheckLimitSwitch(NotificationSwitch(view, other), false);
                    Toggle(NotificationSwitch(view, other));
                    Check(Field<VaultData>(view, "demoNotificationSettings").MutedBudgetAccounts.Count == 0);
                    Toggle(NotificationSwitch(view, extra));
                    CheckLimitSwitch(NotificationSwitch(view, alias), false);
                    CheckLimitSwitch(NotificationSwitch(view, other), true);
                }
                finally { view.Window.Close(); }
            });
            test("Budget limit accepts only the exact command and does not launch Bridge in demo mode", delegate
            {
                var cancelled = new System.Threading.CancellationToken(true);
                var query = BridgeQuotaReader.RoutingAsync("budget-limit", "{}", cancelled);
                try { query.GetAwaiter().GetResult(); }
                catch (OperationCanceledException) { }
                Check(query.IsCanceled);
                bool rejected = false;
                try { BridgeQuotaReader.RoutingAsync("budget-limit --disable", "{}", cancelled); }
                catch (ArgumentException) { rejected = true; }
                Check(rejected);
                var view = new MainView(true);
                try
                {
                    var box = Field<CheckBox>(view, "budgetLimit");
                    Check(!box.IsEnabled && box.IsChecked == true && Field<TextBlock>(view, "budgetLimitNote").Text.Contains("示範"));
                }
                finally { view.Window.Close(); }
            });
            test("Budget limit saves and reloads independently with no account, unavailable models and routing drafts", delegate
            {
                var view = new MainView(true);
                try
                {
                    view.RebuildRows(new Account[0], null);
                    Check(((Border)view.Window.FindName("SecondaryFallback")).Visibility == Visibility.Visible);
                    typeof(MainView).GetField("budgetAccounts", PrivateInstance).SetValue(view, new BudgetAccount[0]);
                    var calls = new List<string>();
                    bool saved = true;
                    view.BudgetRequest = (command, input, token) => {
                        calls.Add(command + " " + input);
                        if (command == "budget-status") return Task.FromResult(Json.Encode(new { Day = "today", Accounts = new object[0] }));
                        if (input != "{}") saved = (bool)Json.Object(input)["Enabled"];
                        return Task.FromResult(Json.Encode(new { Ok = true, Enabled = saved, Error = "" }));
                    };
                    Click(view, "RoutingRefresh");
                    var box = Field<CheckBox>(view, "budgetLimit");
                    Check(box.IsChecked == true && box.IsEnabled && box.IsTabStop && box.Focusable && (string)box.Content == "啟用用量限制");
                    Check(System.Windows.Automation.AutomationProperties.GetHelpText(box).Contains("平台"));
                    var image = Field<ComboBox>(view, "routingImage");
                    image.SelectedValue = "antigravity:image";
                    view.BindCodexModels(new CodexModelResponse { available = false, model = "offline", reasoning_effort = "automatic" }, false);
                    var model = Field<ComboBox>(view, "codexModel");
                    model.SelectedValue = "automatic";
                    var status = Field<TextBlock>(view, "routingStatus").Text;
                    var busy = typeof(MainView).GetMethod("SetRoutingBusy", PrivateInstance);
                    busy.Invoke(view, new object[] { true });
                    Check(!model.IsEnabled && box.IsEnabled);
                    // Feed Space directly to WPF without activating a window or sending system input.
                    using (var source = new HwndSource(new HwndSourceParameters("BudgetLimitTest", 1, 1) { WindowStyle = 0 }))
                    {
                        foreach (var keyEvent in new[] { Keyboard.KeyDownEvent, Keyboard.KeyUpEvent })
                            box.RaiseEvent(new KeyEventArgs(Keyboard.PrimaryDevice, source, 0, Key.Space) { RoutedEvent = keyEvent });
                    }
                    Check(box.IsChecked == false && !saved && Field<TextBlock>(view, "budgetLimitNote").Text == "已儲存");
                    Check(((TextBlock)view.Window.FindName("BudgetStatus")).Text.Contains("已關閉"));
                    Check((string)image.SelectedValue == "antigravity:image" && (string)model.SelectedValue == "automatic");
                    Check(Field<bool>(view, "codexDirty") && Field<TextBlock>(view, "routingStatus").Text == status);
                    busy.Invoke(view, new object[] { false });
                    box.IsChecked = true;
                    Click(view, "RoutingRefresh");
                    Check(box.IsChecked == false);
                    Toggle(box);
                    Check(saved && box.IsChecked == true);
                    Check(calls.SequenceEqual(new[] { "budget-limit {}", "budget-limit {\"Enabled\":false}", "budget-status ",
                        "budget-limit {}", "budget-limit {\"Enabled\":true}", "budget-status " }));
                }
                finally { view.Window.Close(); }
            });
            test("Budget limit rejects offline, malformed and mismatched replies and serializes clicks", delegate
            {
                var view = new MainView(true);
                try
                {
                    var box = Field<CheckBox>(view, "budgetLimit");
                    var note = Field<TextBlock>(view, "budgetLimitNote");
                    string reply = null;
                    view.BudgetRequest = (command, input, token) => Task.FromResult(reply);
                    Click(view, "RoutingRefresh");
                    Check(!box.IsEnabled && note.Text.Contains("無法讀取"));
                    reply = Json.Encode(new { Ok = true, Enabled = true, Error = "" });
                    Click(view, "RoutingRefresh");
                    var pending = new TaskCompletionSource<string>();
                    int writes = 0;
                    view.BudgetRequest = (command, input, token) => { writes++; return pending.Task; };
                    Toggle(box);
                    Check(!box.IsEnabled && note.Text.Contains("正在儲存"));
                    box.RaiseEvent(new RoutedEventArgs(CheckBox.ClickEvent));
                    Click(view, "RoutingRefresh");
                    Check(writes == 1);
                    pending.SetResult(null);
                    box.Dispatcher.Invoke(System.Windows.Threading.DispatcherPriority.ApplicationIdle, new Action(delegate { }));
                    Check(box.IsEnabled && box.IsChecked == true && note.Text.Contains("無法確認"));
                    foreach (string failed in new[] { "invalid", "{\"Ok\":true,\"Error\":\"\"}", "{\"Ok\":false,\"Enabled\":false,\"Error\":\"\"}",
                        "{\"Ok\":true,\"Enabled\":\"false\",\"Error\":\"\"}", "{\"Ok\":true,\"Enabled\":false,\"Error\":\"failed\"}", reply })
                    {
                        view.BudgetRequest = (command, input, token) => Task.FromResult(failed);
                        Toggle(box);
                        Check(box.IsChecked == true && box.IsEnabled && note.Text.Contains("無法確認"));
                    }
                    view.BudgetRequest = (command, input, token) => { throw new InvalidOperationException(); };
                    Click(view, "RoutingRefresh");
                    Check(!box.IsEnabled && box.IsChecked == true && note.Text.Contains("無法讀取"));
                }
                finally { view.Window.Close(); }
            });
            test("Budget limit suppresses stale secondary alerts and pauses while preserving usage and primary planning", delegate
            {
                var view = new MainView(true);
                try
                {
                    var legacy = Json.Decode<BudgetAccount>("{\"Account\":\"secondary-id\",\"Role\":\"secondary\",\"Day\":\"today\",\"Paused\":true}");
                    Check(legacy.LimitEnabled && legacy.SecondaryPaused);
                    var primary = new BudgetAccount { Account = "primary-id", Role = "primary", Day = "today", LimitEnabled = false,
                        Fresh = true, ApiRemaining = 82, DailyAvailable = 70, ReserveDays = 1, Warn = true };
                    Check(primary.NeedsWarning);
                    primary.Acknowledged = true;
                    var disabled = new BudgetAccount { Account = legacy.Account, Role = legacy.Role, Day = legacy.Day, LimitEnabled = false,
                        Fresh = true, ApiRemaining = 37, DailyAvailable = 1, ReserveDays = 3, Paused = true, Warn = true };
                    var old = new TaskCompletionSource<string>();
                    int reads = 0;
                    string before = Json.Encode(new { Day = "today", Accounts = new[] { primary, legacy } });
                    string after = Json.Encode(new { Day = "today", Accounts = new[] { primary, disabled } });
                    view.BudgetRequest = (command, input, token) => {
                        if (command == "budget-limit") return Task.FromResult(Json.Encode(new { Ok = true, Enabled = input == "{}", Error = "" }));
                        reads++;
                        return reads == 2 ? old.Task : Task.FromResult(reads == 1 ? before : after);
                    };
                    Click(view, "RoutingRefresh");
                    Click(view, "BudgetPlan");
                    var refresh = typeof(MainView).GetMethod("RefreshBudget", PrivateInstance);
                    refresh.Invoke(view, new object[] { "budget-status" });
                    var allow = Button(view, "BudgetAllow");
                    Check(allow.Visibility == Visibility.Visible);
                    var stale = new Window();
                    bool closed = false;
                    stale.Closed += delegate {
                        closed = true;
                        typeof(MainView).GetField("budgetDialog", PrivateInstance).SetValue(view, null);
                    };
                    typeof(MainView).GetField("budgetDialog", PrivateInstance).SetValue(view, stale);
                    typeof(MainView).GetField("budgetDialogAccount", PrivateInstance).SetValue(view, legacy);
                    refresh.Invoke(view, new object[] { "budget-status" });
                    var box = Field<CheckBox>(view, "budgetLimit");
                    Toggle(box);
                    Check(closed && allow.Visibility == Visibility.Collapsed && reads == 2);
                    old.SetResult(before);
                    box.Dispatcher.Invoke(System.Windows.Threading.DispatcherPriority.ApplicationIdle, new Action(delegate { }));
                    Check(reads == 3 && box.IsChecked == false && ((TextBlock)view.Window.FindName("BudgetStatus")).Text.Contains("已關閉"));
                    Check(!(bool)typeof(MainView).GetMethod("IsBudgetSecondaryPaused", PrivateInstance).Invoke(view, new object[] { legacy.Account }));
                    Check(!disabled.NeedsWarning && allow.Visibility == Visibility.Collapsed && Field<Window>(view, "budgetDialog") == null);
                    var rows = ((StackPanel)view.Window.FindName("BudgetEditors")).Children.Cast<DockPanel>()
                        .Select(row => ((StackPanel)row.Children[1]).Children.OfType<TextBlock>().Last().Text).ToArray();
                    Check(rows[0].Contains("今日可用 70%") && rows[1].Contains("API 剩餘 37%") && rows[1].Contains("已關閉") && !rows[1].Contains("今日可用"));
                }
                finally { view.Window.Close(); }
            });
            test("Routing validates secondary model choices and keeps draft selections", delegate
            {
                var view = new MainView(true);
                try
                {
                    Func<string, object> field = name => typeof(MainView).GetField(name, BindingFlags.Instance | BindingFlags.NonPublic).GetValue(view);
                    var model = (ComboBox)field("codexModel");
                    var effort = (ComboBox)field("codexEffort");
                    const string astra = "gpt-6.3-astra", luna = "gpt-6-luna";
                    var response = Json.Decode<CodexModelResponse>(Json.Encode(new {
                        model = astra, reasoning_effort = "ultra", available = true,
                        models = new[] {
                            new { model = astra, displayName = "GPT-6.3 Astra", efforts = new[] { "medium", "ultra" } },
                            new { model = luna, displayName = "GPT-6 Luna", efforts = new[] { "low", "max" } }
                        }
                    }));
                    view.BindCodexModels(response, false);
                    Check((string)model.SelectedValue == astra && (string)effort.SelectedValue == "ultra");
                    model.SelectedValue = luna;
                    Check((string)effort.SelectedValue == "automatic" && !effort.Items.Cast<RoutingOption>().Any(o => o.Id == "ultra"));
                    effort.SelectedValue = "max";
                    view.BindCodexModels(response, true);
                    Check((string)model.SelectedValue == luna && (string)effort.SelectedValue == "max");
                    model.SelectedValue = "automatic";
                    Check(!effort.IsEnabled && (string)effort.SelectedValue == "automatic");
                    model.SelectedValue = astra;
                    Check((string)effort.SelectedValue == "ultra");
                    response.available = false;
                    response.reason = "尚未確認";
                    view.BindCodexModels(response, false);
                    Check((string)model.SelectedValue == astra && !((RoutingOption)model.SelectedItem).Available);
                    Check((string)effort.SelectedValue == "ultra" && ((TextBlock)field("codexModelNote")).Text.Contains("尚未確認"));
                    model.SelectedValue = "automatic";
                    Check((string)effort.SelectedValue == "automatic" && (bool)field("codexDirty"));
                }
                finally { view.Window.Close(); }
            });
            test("Routing Bridge tasks keep the selected ID and reset cancellation when the target changes", delegate
            {
                var view = new MainView(true);
                try
                {
                    view.Workspace.Select(Section.Tasks);
                    var list = (ListBox)view.Window.FindName("TaskList");
                    var detail = (FrameworkElement)view.Window.FindName("TaskDetails");
                    Func<TaskEntry> entry = () => (TaskEntry)detail.DataContext;
                    var cancel = Button(view, "CancelTask");
                    var first = new BridgeTask { task_id = new string('a', 32), provider = "Claude Code", status = "queued" };
                    var second = new BridgeTask { task_id = new string('a', 31) + "b", provider = "Codex", status = "running",
                        requested_model = "astra", requested_reasoning_effort = "ultra", actual_model = "luna", actual_reasoning_effort = "low" };
                    view.Tasks.Bind(new[] { first, second });
                    Check(entry().Source.Contains("Claude Code") && entry().Actual == "未回報 · 未回報");
                    Check(cancel.Visibility == Visibility.Visible);
                    cancel.RaiseEvent(new RoutedEventArgs(System.Windows.Controls.Button.ClickEvent));
                    Check(view.Tasks.History.Confirmation == first.task_id);
                    list.SelectedIndex = 1;
                    Check(view.Tasks.History.Confirmation == null);
                    var selected = list.SelectedItem;
                    second.progress = "使用工具中";
                    view.Tasks.Bind(new[] { second, first });
                    Check(list.SelectedItem == selected && entry().Id == second.task_id && entry().Progress == "使用工具中");
                    Check(entry().Requested == "astra · ultra" && entry().Actual == "luna · low");
                    second.cancel_requested = true;
                    view.Tasks.Bind(new[] { second, first });
                    Check(cancel.Visibility == Visibility.Collapsed && entry().State == "取消中");
                    second.status = "failed";
                    second.error_summary = "已達額度上限";
                    view.Tasks.Bind(new[] { second });
                    Check(cancel.Visibility == Visibility.Collapsed && entry().Error == "已達額度上限");
                    view.Tasks.Bind(new BridgeTask[0]);
                    Check(list.Items.Count == 0 && detail.DataContext == null && detail.Visibility == Visibility.Collapsed);
                }
                finally { view.Window.Close(); }
            });
            test("Roster task cancellation only accepts complete IDs", delegate
            {
                foreach (string bad in new[] { "", "--help", new string('a', 32) + "\n", new string('z', 32) })
                {
                    bool rejected = false;
                    try { BridgeQuotaReader.RosterTasksAsync(System.Threading.CancellationToken.None, bad); }
                    catch (ArgumentException) { rejected = true; }
                    Check(rejected);
                }
            });
            test("Settings reads permit only the two exact read-only commands on startup retry", delegate
            {
                var cancelled = new CancellationToken(true);
                foreach (string command in new[] { "routing", "codex-models --settings-only" })
                {
                    var read = BridgeQuotaReader.ReadSettingsAsync(command, true, cancelled);
                    try { read.GetAwaiter().GetResult(); }
                    catch (OperationCanceledException) { }
                    Check(read.IsCanceled);
                }
                foreach (string command in new[] { "save-routing", "codex-models --settings-only --model automatic --reasoning-effort automatic",
                    "auth claude --provider claude", "roster-tasks", "budget-limit", "quota --overview" })
                {
                    bool rejected = false;
                    try { BridgeQuotaReader.ReadSettingsAsync(command, true, cancelled); }
                    catch (ArgumentException) { rejected = true; }
                    Check(rejected);
                }
            });
            test("Secondary model command rejects non-token arguments before launching Bridge", delegate
            {
                foreach (string bad in new[] { "--help", "astra --other", "abc\n", "gpt\"x" })
                {
                    bool rejected = false;
                    try { BridgeQuotaReader.CodexModelsAsync(bad, "ultra"); }
                    catch (ArgumentException) { rejected = true; }
                    Check(rejected);
                }
            });
            test("Routing expands new rules and retains invalid drafts through refresh", delegate
            {
                var view = new MainView(true);
                try
                {
                    var flags = BindingFlags.Instance | BindingFlags.NonPublic;
                    Func<string, object> field = name => typeof(MainView).GetField(name, flags).GetValue(view);
                    var rules = (System.Collections.Generic.List<RoutingRule>)field("routingRules");
                    var expanded = (System.Collections.Generic.HashSet<RoutingRule>)field("expandedRules");
                    var boxes = (System.Collections.Generic.Dictionary<RoutingRule, TextBox>)field("percentBoxes");
                    Check(expanded.Count == 0);
                    ((Button)field("routingAdd")).RaiseEvent(new RoutedEventArgs(System.Windows.Controls.Button.ClickEvent));
                    var draft = rules.Last();
                    Check(expanded.SetEquals(new[] { draft }));
                    boxes[draft].Text = "101";
                    Click(view, "RoutingRefresh");
                    Check(boxes[draft].Text == "101" && expanded.Contains(draft));
                    Click(view, "RoutingSave");
                    Check(((TextBlock)field("routingStatus")).Text.Contains("0 至 100"));
                    boxes[draft].Text = "12.5";
                    Click(view, "RoutingSave");
                    Check(draft.Percent == 12.5 && ((TextBlock)field("routingStatus")).Text.Contains("未寫入"));
                    var models = (StackPanel)field("modelList");
                    Check(models.Visibility == Visibility.Collapsed && models.Children.Count == 4);
                    ((Button)field("showModels")).RaiseEvent(new RoutedEventArgs(System.Windows.Controls.Button.ClickEvent));
                    Check(models.Visibility == Visibility.Visible);
                }
                finally { view.Window.Close(); }
            });
            test("Routing profile selectors use saved names, swap accounts, and reject duplicate automatic roles", delegate
            {
                var view = new MainView(true);
                try
                {
                    Click(view, "ProfileRolesButton");
                    var flags = BindingFlags.Instance | BindingFlags.NonPublic;
                    var first = (ComboBox)typeof(MainView).GetField("routingPrimary", flags).GetValue(view);
                    var second = (ComboBox)typeof(MainView).GetField("routingSecondary", flags).GetValue(view);
                    var list = (ListBox)view.Window.FindName("AccountList");
                    var a = ((AccountRow)list.Items[0]).Account; var b = ((AccountRow)list.Items[1]).Account;
                    Check(first.Items.Cast<RoutingOption>().Any(o => o.Id == a.Id && o.Name.Contains(a.DisplayName)));
                    first.SelectedValue = a.Id; second.SelectedValue = b.Id;
                    first.SelectedValue = b.Id;
                    Check((string)first.SelectedValue == b.Id && (string)second.SelectedValue == a.Id);
                    var data = (RoutingResponse)typeof(MainView).GetField("routingData", flags).GetValue(view);
                    data.EffectivePrimary = a.Id; data.EffectiveSecondary = a.Id;
                    first.SelectedValue = ""; second.SelectedValue = "";
                    var save = (Button)typeof(MainView).GetField("routingSave", flags).GetValue(view);
                    save.RaiseEvent(new RoutedEventArgs(System.Windows.Controls.Button.ClickEvent));
                    Check(((TextBlock)typeof(MainView).GetField("routingStatus", flags).GetValue(view)).Text.Contains("不能使用相同帳號"));
                }
                finally { view.Window.Close(); }
            });
            test("Quota transport distinguishes an absent limit from an exhausted limit", delegate
            {
                Func<double, string> payload = value => Json.Encode(new[] { new { Name = "Test", Source = "Agent",
                    Lines = new[] { new { Label = "A", Remaining = (double?)value }, new { Label = "B", Remaining = (double?)null } } } });
                var parsed = BridgeQuotaReader.Parse(payload(0)).Single();
                Check(parsed.Lines[0].Known && parsed.Lines[0].Percent == "0%");
                Check(!parsed.Lines[1].Known && parsed.Lines[1].Percent == "未提供");
                Check(BridgeQuotaReader.Parse(payload(110)).Single().Lines.Length == 0);
                Check(BridgeQuotaReader.Parse("invalid private sentinel").Single().Note.IndexOf("sentinel") < 0);
            });
            test("The Roster title bar uses app colors and preserves caption and resize hit regions", delegate
            {
                var view = new MainView(true);
                try
                {
                    var chrome = System.Windows.Shell.WindowChrome.GetWindowChrome(view.Window);
                    var bar = (Border)view.Window.FindName("RosterTitleBar");
                    Check(ReferenceEquals(bar.Background, RosterTheme.Surface));
                    Check(ReferenceEquals(bar.BorderBrush, RosterTheme.Line));
                    Check(chrome.CornerRadius.TopLeft == 10 && chrome.CaptionHeight > 0 && chrome.ResizeBorderThickness.Top > 0);
                    Check(chrome.GlassFrameThickness == new Thickness(0) && !chrome.UseAeroCaptionButtons);
                    Check(((TextBlock)view.Window.FindName("RosterVersion")).Text == "v" + RosterUpdate.Current);
                    if (RosterUpdate.PublicKey == null)
                    {
                        Click(view, "CheckUpdateButton");
                        Check(((TextBlock)view.Window.FindName("UpdateStatus")).Text.Contains("公鑰"));
                    }
                    foreach (string name in new[] { "CheckUpdateButton", "CaptionMinimizeButton", "CaptionMaximizeButton", "CaptionCloseButton" })
                    {
                        var button = Button(view, name);
                        Check(button.Focusable && System.Windows.Shell.WindowChrome.GetIsHitTestVisibleInChrome(button));
                        Check(!String.IsNullOrEmpty(System.Windows.Automation.AutomationProperties.GetName(button)));
                    }
                }
                finally { view.Window.Close(); }
            });
            test("Brand artwork has an unframed sidebar logo and a native window icon", delegate
            {
                var view = new MainView(true);
                try
                {
                    var logo = (Image)view.Window.FindName("RosterLogo");
                    var icon = (System.Windows.Media.Imaging.BitmapSource)view.Window.Icon;
                    Check(logo.Source.Width > logo.Width && logo.Width == 118 && logo.Height == logo.Width);
                    Check(LogicalTreeHelper.GetParent(logo) is StackPanel && view.Window.FindName("RosterHeaderIcon") == null);
                    Check(icon.PixelWidth == 32);
                    Check(ReferenceEquals(view.Window.Background, RosterTheme.Canvas));
                    Check(ReferenceEquals(Button(view, "AddButton").Background, RosterTheme.Primary));
                    new System.Windows.Interop.WindowInteropHelper(view.Window).EnsureHandle();
                    var dialog = (Window)typeof(MainView).GetMethod("CreateThemedDialog", BindingFlags.Instance | BindingFlags.NonPublic)
                        .Invoke(view, new object[] { "Preview", 430.0 });
                    try { Check(ReferenceEquals(dialog.Icon, icon) && ReferenceEquals(dialog.Background, RosterTheme.Canvas)); }
                    finally { dialog.Close(); }
                }
                finally { view.Window.Close(); }
            });
            test("Roster consolidates updates and keeps advanced controls collapsed by default", delegate
            {
                var view = new MainView(true);
                try
                {
                    var advanced = (Expander)view.Window.FindName("AdvancedOptions");
                    Check(!advanced.IsExpanded);
                    Check(view.Window.FindName("StopCodexButton") == null && view.Window.FindName("RefreshButton") == null);
                    Check(Button(view, "UsageButton").IsEnabled && Button(view, "OpenAppButton") != null);
                    Check(Button(view, "DesktopControlButton").Content.ToString() == "連線設定…");
                    advanced.IsExpanded = true;
                    Check(Button(view, "ContinueDesktopButton") != null && Button(view, "IntegrationButton") != null);
                }
                finally { view.Window.Close(); }
            });
            test("Automatic continuation button toggles its preference without sending or changing the selected account", delegate
            {
                var view = new MainView(true);
                try
                {
                    var list = (ListBox)view.Window.FindName("AccountList");
                    var selected = list.SelectedItem;
                    string auth = ((AccountRow)selected).Account.Auth;
                    Check(Button(view, "ContinueDesktopButton").Content.ToString() == "關閉自動續跑");
                    Click(view, "ContinueDesktopButton");
                    Check(Button(view, "ContinueDesktopButton").Content.ToString() == "開啟自動續跑");
                    Check(((TextBlock)view.Window.FindName("ContinuationModeText")).Text == "自動續跑：已關閉");
                    Click(view, "ContinueDesktopButton");
                    Check(Button(view, "ContinueDesktopButton").Content.ToString() == "關閉自動續跑");
                    Check(((TextBlock)view.Window.FindName("ContinuationModeText")).Text.Contains("版本尚未確認"));
                    Check(ReferenceEquals(selected, list.SelectedItem) && ((AccountRow)selected).Account.Auth == auth);
                }
                finally { view.Window.Close(); }
            });
            test("Desktop startup failure preserves the active monitor and saved preference", delegate
            {
                var view = new MainView(false);
                var flags = BindingFlags.Instance | BindingFlags.NonPublic;
                string root = System.IO.Path.Combine(System.IO.Path.GetTempPath(), "roster-monitor-" + Guid.NewGuid().ToString("N"));
                try
                {
                    var vault = new Vault(root);
                    vault.Data.AutoMonitorEnabled = true;
                    vault.Save();
                    int cancelledQuotaWaits = 0;
                    var monitor = new AutoSwitchController(new AutoSwitchHost
                    {
                        ReadCurrent = () => null, ReadAccounts = () => vault.Data.Accounts,
                        QueryUsage = (account, token) => Task.FromResult<AccountUsage>(null),
                        WaitForRuntimeExit = token => Task.FromResult(0), ConfirmRuntimeQuiet = token => Task.FromResult(0),
                        PrepareApply = (account, expected, token) => Task.FromResult<Action>(() => { }), Launch = () => Task.FromResult(0),
                        CancelQuotaWait = () => { cancelledQuotaWaits++; return Task.FromResult(0); }
                    });
                    typeof(MainView).GetField("vault", flags).SetValue(view, vault);
                    typeof(MainView).GetField("automatic", flags).SetValue(view, monitor);
                    typeof(MainView).GetField("monitorRequested", flags).SetValue(view, true);
                    typeof(MainView).GetMethod("SetMonitorCheck", flags).Invoke(view, new object[] { true });
                    var timer = (System.Windows.Threading.DispatcherTimer)typeof(MainView).GetField("monitorTimer", flags).GetValue(view);
                    timer.Start();
                    monitor.Enable();

                    Func<Task> attempt = () => { throw new UserError("Synthetic desktop startup failure."); };
                    var operation = (Task)typeof(MainView).GetMethod("RunManual", flags).Invoke(view, new object[] { attempt, true });
                    operation.GetAwaiter().GetResult();

                    Check(monitor.Enabled && timer.IsEnabled && cancelledQuotaWaits == 0);
                    Check(((CheckBox)view.Window.FindName("MonitorCheck")).IsChecked == true);
                    Check(new Vault(root).Data.AutoMonitorEnabled);
                }
                finally
                {
                    view.Window.Close();
                    if (System.IO.Directory.Exists(root)) System.IO.Directory.Delete(root, true);
                }
            });
            test("Automatic continuation badge distinguishes an enabled preference from an unsupported version and busy operations", delegate
            {
                var view = new MainView(true);
                try
                {
                    var flags = System.Reflection.BindingFlags.Instance | System.Reflection.BindingFlags.NonPublic;
                    var support = typeof(MainView).GetField("continuationSupport", flags);
                    var enabled = typeof(MainView).GetProperty("DesktopContinuationEnabled", flags);
                    var update = typeof(MainView).GetMethod("UpdateButtons", flags);
                    string fixture = System.IO.Path.Combine(System.IO.Path.GetTempPath(), Guid.NewGuid().ToString("N"));
                    typeof(MainView).GetField("runtimes", flags).SetValue(view, new RuntimeCoordinator(fixture, fixture));
                    Check(!(bool)enabled.GetValue(view, null));
                    support.SetValue(view, DesktopContinuationSupport.Supported);
                    Check((bool)enabled.GetValue(view, null));
                    support.SetValue(view, DesktopContinuationSupport.LocalWorkOnly);
                    Check(!(bool)enabled.GetValue(view, null));
                    update.Invoke(view, null);
                    Check(((TextBlock)view.Window.FindName("ContinuationModeText")).Text.Contains("暫不支援桌面續跑"));
                    var detail = (TextBlock)view.Window.FindName("ContinuationStatusText");
                    Check(detail.Visibility == Visibility.Collapsed);
                    typeof(MainView).GetField("monitorRequested", flags).SetValue(view, true);
                    update.Invoke(view, null);
                    Check(detail.Visibility == Visibility.Visible && detail.Text.Contains("手動續跑"));
                    Check(Button(view, "ContinueDesktopButton").Content.ToString() == "關閉自動續跑");
                    support.SetValue(view, DesktopContinuationSupport.Unverified);
                    Check(!(bool)enabled.GetValue(view, null));
                    update.Invoke(view, null);
                    Check(((TextBlock)view.Window.FindName("ContinuationModeText")).Text.Contains("版本未通過驗證，暫不執行"));
                    Check(((TextBlock)view.Window.FindName("ContinuationStatusText")).Visibility == Visibility.Collapsed);
                    typeof(MainView).GetField("busy", flags).SetValue(view, true);
                    update.Invoke(view, null);
                    Check(!Button(view, "ContinueDesktopButton").IsEnabled);
                    typeof(MainView).GetField("busy", flags).SetValue(view, false);
                }
                finally { view.Window.Close(); }
            });
            test("Automatic continuation on and off preferences survive reopening the encrypted vault", delegate
            {
                string root = System.IO.Path.Combine(System.IO.Path.GetTempPath(), "CodexAccountSwitcher-continue-toggle-" + Guid.NewGuid().ToString("N"));
                try
                {
                    var vault = new Vault(root);
                    vault.Data.AutoContinueDesktop = false; vault.Save();
                    vault = new Vault(root); Check(vault.Data.AutoContinueDesktop == false);
                    vault.Data.AutoContinueDesktop = true; vault.Save();
                    Check(new Vault(root).Data.AutoContinueDesktop == true);
                }
                finally
                {
                    Check(System.IO.Path.GetDirectoryName(root).TrimEnd('\\') == System.IO.Path.GetTempPath().TrimEnd('\\'));
                    ManagedBridge.EnsureNoReparsePoint(root); if (System.IO.Directory.Exists(root)) System.IO.Directory.Delete(root, true);
                }
            });
            test("Account order buttons preserve selection, usage snapshots, and boundary states", delegate
            {
                var view = new MainView(true);
                try
                {
                    var list = (ListBox)view.Window.FindName("AccountList");
                    var selected = (AccountRow)list.SelectedItem;
                    var usage = selected.Usage;
                    string auth = selected.Account.Auth;
                    Check(list.SelectedIndex == 1 && Button(view, "MoveUpButton").IsEnabled && !Button(view, "MoveDownButton").IsEnabled);
                    Click(view, "MoveUpButton");
                    Check(list.SelectedIndex == 0 && ReferenceEquals(list.SelectedItem, selected));
                    Check(ReferenceEquals(selected.Usage, usage) && selected.Account.Auth == auth);
                    Check(selected.Priority == 1 && ((AccountRow)list.Items[1]).Priority == 2);
                    Check(!Button(view, "MoveUpButton").IsEnabled && Button(view, "MoveDownButton").IsEnabled);
                    Click(view, "UsageButton");
                    Check(ReferenceEquals(list.Items[0], selected));
                    Click(view, "MoveDownButton");
                    Check(list.SelectedIndex == 1 && selected.Priority == 2);
                }
                finally { view.Window.Close(); }
            });
            test("Priority selection accepts weekly-only accounts and changes only selection", delegate
            {
                var view = new MainView(true);
                try
                {
                    var list = (ListBox)view.Window.FindName("AccountList");
                    var first = (AccountRow)list.Items[0];
                    var weeklyOnly = (AccountRow)list.Items[1];
                    string currentName = ((TextBlock)view.Window.FindName("CurrentName")).Text;
                    first.SetUsage(new AccountUsage { Weekly = new UsageWindow { RemainingPercent = 0 }, FetchedAt = DateTimeOffset.UtcNow });
                    list.SelectedIndex = 0;
                    Click(view, "SelectPriorityButton");
                    Check(ReferenceEquals(list.SelectedItem, weeklyOnly));
                    Check(weeklyOnly.Availability == UsageAvailability.Available && weeklyOnly.FiveHourText == "未提供");
                    Check(((TextBlock)view.Window.FindName("CurrentName")).Text == currentName);
                    Check(ReferenceEquals(list.Items[0], first) && first.Priority == 1);
                    first.SetUsage(new AccountUsage { Weekly = new UsageWindow { RemainingPercent = 50 }, FetchedAt = DateTimeOffset.UtcNow });
                    Click(view, "SelectPriorityButton");
                    Check(ReferenceEquals(list.SelectedItem, first));
                }
                finally { view.Window.Close(); }
            });
            test("Priority button rechecks expired or failed snapshots at click time", delegate
            {
                var view = new MainView(true);
                try
                {
                    var list = (ListBox)view.Window.FindName("AccountList");
                    var first = (AccountRow)list.Items[0];
                    var second = (AccountRow)list.Items[1];
                    first.Usage.FetchedAt = DateTimeOffset.UtcNow.AddMinutes(-2);
                    second.UsageFailed("Synthetic failure");
                    var before = list.SelectedItem;
                    Click(view, "SelectPriorityButton");
                    Check(ReferenceEquals(before, list.SelectedItem));
                    Check(!Button(view, "SelectPriorityButton").IsEnabled);
                    Check(first.Availability == UsageAvailability.Unknown && second.Availability == UsageAvailability.Unknown);
                }
                finally { view.Window.Close(); }
            });
            test("Weekly samples refresh before expiry and expired lines never imply eligibility", delegate
            {
                var now = DateTimeOffset.UtcNow;
                var row = new AccountRow { Account = Account.Parse(SelfTests.Auth("user", "workspace", "user@example.com", "prolite", "fake")) };
                var usage = new AccountUsage { Weekly = new UsageWindow { RemainingPercent = 97, ResetsAt = now.AddDays(5) }, FetchedAt = now };
                row.SetUsage(usage);
                Check(!row.DueForRefresh(now.AddSeconds(10)) && row.DueForRefresh(now.AddSeconds(45)));
                Check(row.Availability == UsageAvailability.Available && row.UsageNote.Contains("依每週額度判斷"));
                usage.FetchedAt = now.AddSeconds(-61);
                row.Notify();
                Check(row.Availability == UsageAvailability.Unknown && row.UsageNote.Contains("過期"));
                Check(!row.UsageNote.Contains("依每週") && row.Lines.Single().Percent == "97% 舊");
                usage.FetchedAt = now;
                usage.Weekly.ResetsAt = now;
                row.SetUsage(usage);
                Check(row.Lines.Single().Stale && row.Availability == UsageAvailability.Unknown);
                usage.Weekly.ResetsAt = now.AddDays(4);
                row.SetUsage(usage);
                Check(!row.Lines.Single().Stale);
                row.UsageFailed("failed");
                Check(row.Lines.Single().Stale && row.Usage == null && !row.DueForRefresh(now));
            });
            test("A slow provider refresh leaves manual refresh available and cannot overwrite its result", delegate
            {
                var view = new MainView(true);
                try
                {
                    var delayed = new TaskCompletionSource<QuotaCard[]>();
                    var pending = view.UpdateQuotaPage(false, token => delayed.Task);
                    Check(!pending.IsCompleted && Button(view, "UsageButton").IsEnabled);
                    Click(view, "UsageButton");
                    var status = (TextBlock)view.Window.FindName("QuotaStatus");
                    string completed = status.Text;
                    var cards = (ItemsControl)view.Window.FindName("QuotaCards");
                    var latest = cards.ItemsSource;
                    delayed.SetResult(new QuotaCard[0]);
                    System.Windows.Threading.Dispatcher.CurrentDispatcher.Invoke(
                        System.Windows.Threading.DispatcherPriority.ApplicationIdle, new Action(delegate { }));
                    Check(pending.Status == TaskStatus.RanToCompletion && Button(view, "UsageButton").IsEnabled);
                    Check(ReferenceEquals(latest, cards.ItemsSource) && completed == status.Text);
                }
                finally { view.Window.Close(); }
            });
            test("Saved quota refresh isolates sign-in instructions by credential and recovers after a new login", delegate
            {
                var view = new MainView(true);
                try
                {
                    var list = (ListBox)view.Window.FindName("AccountList");
                    var first = (AccountRow)list.Items[0];
                    var second = (AccountRow)list.Items[1];
                    var selected = list.SelectedItem;
                    first.Usage.FetchedAt = second.Usage.FetchedAt = DateTimeOffset.UtcNow.AddSeconds(-45);
                    view.RefreshDueRows((account, token) =>
                    {
                        if (account == first.Account) throw new UserError(UsageSession.SignInRequired);
                        throw new InvalidOperationException("private-token-sentinel");
                    }).GetAwaiter().GetResult();
                    Check(first.AvailabilityText == "需要重新登入" && first.Availability == UsageAvailability.Unknown);
                    Check(first.UsageNote.Contains("＋ 新增帳號") && first.UsageNote.Contains("同一帳號") &&
                        first.UsageNote.Contains("工作區") && !first.UsageNote.Contains(first.AvailabilityText));
                    Check(first.Usage == null && first.Lines.All(line => line.Stale) && !first.DueForRefresh(DateTimeOffset.UtcNow));
                    Check(second.AvailabilityText == "狀態未知 · 請更新額度" && !second.UsageNote.Contains("private-token-sentinel"));
                    Check(!second.UsageNote.Contains("新增帳號") && ReferenceEquals(list.SelectedItem, selected));

                    // Make only this row due again without waiting for the retry interval.
                    var retry = typeof(AccountRow).GetField("retryAfter", PrivateInstance);
                    retry.SetValue(first, DateTimeOffset.MinValue);
                    var steps = first.UsageNote;
                    view.RefreshDueRows((account, token) => Task.FromResult<AccountUsage>(null)).GetAwaiter().GetResult();
                    Check(first.UsageNote == steps && !first.DueForRefresh(DateTimeOffset.UtcNow));
                    retry.SetValue(first, DateTimeOffset.MinValue);
                    view.RefreshDueRows((account, token) => { throw new UserError(UsageSession.Unavailable); }).GetAwaiter().GetResult();
                    Check(first.AvailabilityText == "需要重新登入" && first.UsageNote == steps);
                    retry.SetValue(first, DateTimeOffset.MinValue);
                    const string limited = "查詢過於頻繁，請稍後重試。";
                    view.RefreshDueRows((account, token) => { throw new UserError(limited); }).GetAwaiter().GetResult();
                    Check(first.UsageNote.Contains(limited) && first.AvailabilityText == "狀態未知 · 請更新額度");

                    first.UsageFailed(new UserError(UsageSession.SignInRequired), CancellationToken.None);
                    first.UsageFailed(new UserError(UsageSession.Unavailable), CancellationToken.None);
                    var same = Account.Parse(first.Account.Auth);
                    view.RebuildRows(new[] { second.Account, same }, second.Account.Id);
                    Check(ReferenceEquals(list.Items[1], first) && first.AvailabilityText == "需要重新登入");
                    var replacement = Account.Parse(SelfTests.Auth("personal", same.Workspace, same.Email, same.Plan, "new-login"));
                    Check(replacement.Id == same.Id && replacement.Auth != same.Auth);
                    var delayed = new TaskCompletionSource<AccountUsage>();
                    var pending = view.QuerySavedUsage(same, CancellationToken.None, (account, token) => delayed.Task);
                    view.RebuildRows(new[] { second.Account, replacement }, second.Account.Id);
                    delayed.SetException(new UserError(UsageSession.SignInRequired));
                    view.Window.Dispatcher.Invoke(System.Windows.Threading.DispatcherPriority.ApplicationIdle, new Action(delegate { }));
                    Check(pending.IsFaulted && pending.Exception.InnerException is UserError);
                    var fresh = (AccountRow)list.Items[1];
                    Check(fresh.AvailabilityText == "狀態未知 · 請更新額度" && fresh.UsageNote == "尚未查詢額度");
                    Check(fresh.DueForRefresh(DateTimeOffset.UtcNow) && ReferenceEquals(list.SelectedItem, second));
                    fresh.UsageFailed(new UserError(UsageSession.Unavailable), CancellationToken.None);
                    Check(fresh.AvailabilityText == "狀態未知 · 請更新額度" && fresh.UsageNote == UsageSession.Unavailable);
                }
                finally { view.Window.Close(); }
            });
            test("Saved quota foreground queries update the bound card and propagate failures to the monitor", delegate
            {
                var view = new MainView(true);
                try
                {
                    var content = (FrameworkElement)view.Window.Content;
                    var bounds = new Size(view.Window.Width, view.Window.Height);
                    content.Measure(bounds);
                    content.Arrange(new Rect(new Point(), bounds));
                    content.UpdateLayout();
                    var list = (ListBox)view.Window.FindName("AccountList");
                    var row = (AccountRow)list.Items[0];
                    var card = (ListBoxItem)list.ItemContainerGenerator.ContainerFromIndex(0);
                    var labels = Descendants<TextBlock>(card).Where(t => t.DataContext == row).ToList();
                    var title = labels.Single(t => t.Text == row.AvailabilityText);
                    var note = labels.Single(t => t.Text == row.UsageNote);
                    var error = new UserError(UsageSession.SignInRequired);
                    var failed = view.QuerySavedUsage(row.Account, CancellationToken.None, (account, token) => { throw error; });
                    Check(failed.IsFaulted && ReferenceEquals(failed.Exception.InnerException, error));
                    Check(title.Text == "需要重新登入" && note.Text.Contains("＋ 新增帳號") && !note.Text.Contains(title.Text));
                    var steps = note.Text;
                    var retry = view.QuerySavedUsage(row.Account, CancellationToken.None,
                        (account, token) => { throw new UserError(UsageSession.Unavailable); });
                    Check(retry.IsFaulted && retry.Exception.InnerException is UserError);
                    Check(title.Text == "需要重新登入" && note.Text == steps);
                    var sample = new AccountUsage { Weekly = new UsageWindow { RemainingPercent = 80 }, FetchedAt = DateTimeOffset.UtcNow };
                    view.QuerySavedUsage(row.Account, CancellationToken.None, (account, token) => Task.FromResult(sample)).GetAwaiter().GetResult();
                    Check(title.Text == "額度可用" && !note.Text.Contains("新增帳號") && row.Usage == sample);
                }
                finally { view.Window.Close(); }
            });
            test("Saved quota retries preserve sign-in steps until a specific error or successful sample replaces them", delegate
            {
                var row = new AccountRow { Account = Account.Parse(SelfTests.Auth("a", "w", "a@example.com", "plus", "fake")) };
                var token = CancellationToken.None;
                row.UsageFailed(new UserError(UsageSession.SignInRequired), token);
                var steps = row.UsageNote;
                foreach (var failure in new Exception[] { null, new UserError(null), new UserError("  "), new Exception("private"),
                    new OperationCanceledException("private") })
                {
                    row.UsageFailed(failure, token);
                    Check(row.AvailabilityText == "需要重新登入" && row.UsageNote == steps);
                }
                row.BeginUsage();
                Check(row.AvailabilityText == "查詢中");
                row.UsageFailed(new InvalidOperationException("private"), token);
                Check(row.AvailabilityText == "需要重新登入" && row.UsageNote == steps);
                foreach (string reason in new[] { "查詢過於頻繁，請稍後重試。", "查詢使用上限逾時，請稍後重試。",
                    "此帳號或工作區沒有查詢使用上限的權限。", "使用上限查詢服務暫時異常，請稍後重試。",
                    "無法連線至使用上限查詢服務，請確認網路連線後重試。", "目前的 Codex 登入工具不支援額度查詢。請更新 Codex 後重試。",
                    UsageSession.SignInRequired + "（不同錯誤）" })
                {
                    row.UsageFailed(new UserError(UsageSession.SignInRequired), token);
                    row.UsageFailed(new UserError(UsageSession.Unavailable), token);
                    Check(row.AvailabilityText == "需要重新登入" && row.UsageNote == steps);
                    row.UsageFailed(new UserError(reason), token);
                    Check(row.AvailabilityText == "狀態未知 · 請更新額度" && row.UsageNote == reason);
                }
                row.UsageFailed(new UserError(UsageSession.SignInRequired), token);
                row.SetUsage(new AccountUsage { Weekly = new UsageWindow { RemainingPercent = 0 }, FetchedAt = DateTimeOffset.UtcNow });
                Check(row.AvailabilityText == "額度已用完" && !row.UsageNote.Contains("新增帳號"));
                row.UsageFailed(new UserError(UsageSession.SignInRequired), token);
                row.SetUsage(new AccountUsage { Weekly = new UsageWindow { RemainingPercent = 75 }, FetchedAt = DateTimeOffset.UtcNow });
                Check(row.AvailabilityText == "額度可用" && !row.Lines.Single().Stale && !row.UsageNote.Contains("新增帳號"));
            });
            test("Saved quota errors hide exception details and ignore canceled or blank user messages", delegate
            {
                var row = new AccountRow();
                foreach (var failure in new Exception[] { new UserError(UsageSession.Unavailable), new Exception(UsageSession.SignInRequired), new UserError(null), new UserError("  "),
                    new OperationCanceledException("secret"), new Exception("secret", new UserError(UsageSession.SignInRequired)) })
                {
                    row.BeginUsage();
                    row.UsageFailed(failure, CancellationToken.None);
                    Check(row.AvailabilityText == "狀態未知 · 請更新額度" && !String.IsNullOrWhiteSpace(row.UsageNote));
                    Check(row.UsageNote == (failure is OperationCanceledException ? "查詢已取消，請重新更新額度。" : UsageSession.Unavailable));
                }
                row.UsageFailed(new UserError(UsageSession.SignInRequired), new CancellationToken(true));
                Check(row.UsageNote.Contains("取消") && row.AvailabilityText == "狀態未知 · 請更新額度");
            });
            test("Saved rows refresh independently and late results cannot undo a foreground failure", delegate
            {
                var view = new MainView(true);
                try
                {
                    var list = (ListBox)view.Window.FindName("AccountList");
                    var first = (AccountRow)list.Items[0];
                    var second = (AccountRow)list.Items[1];
                    first.Usage.FetchedAt = second.Usage.FetchedAt = DateTimeOffset.UtcNow.AddSeconds(-45);
                    var delayed = new TaskCompletionSource<AccountUsage>();
                    var updated = new AccountUsage { Weekly = new UsageWindow { RemainingPercent = 84 }, FetchedAt = DateTimeOffset.UtcNow };
                    var pending = view.RefreshDueRows((account, token) =>
                        account == first.Account ? delayed.Task : Task.FromResult(updated));
                    Check(!pending.IsCompleted && second.Usage == updated && first.Availability == UsageAvailability.Available);
                    int duplicates = 0;
                    view.RefreshDueRows((account, token) => { duplicates++; return Task.FromResult(updated); }).GetAwaiter().GetResult();
                    Check(duplicates == 0);
                    first.BeginUsage();
                    Check(first.BackgroundRead.IsCancellationRequested);
                    first.UsageFailed("foreground");
                    delayed.SetResult(updated);
                    System.Windows.Threading.Dispatcher.CurrentDispatcher.Invoke(
                        System.Windows.Threading.DispatcherPriority.ApplicationIdle, new Action(delegate { }));
                    Check(pending.Status == TaskStatus.RanToCompletion && first.BackgroundRead == null && first.Usage == null);
                    Check(first.UsageNote.Contains("foreground") && second.Availability == UsageAvailability.Available);
                    second.Usage.FetchedAt = DateTimeOffset.UtcNow.AddMinutes(-2);
                    view.RefreshDueRows((account, token) => { throw new UserError("failed"); }).GetAwaiter().GetResult();
                    Check(second.Usage == null && second.Lines.Single().Stale && second.BackgroundRead == null);
                }
                finally { view.Window.Close(); }
            });
            test("Usage badges distinguish querying, exhausted, missing, and stale snapshots", delegate
            {
                var row = new AccountRow();
                Check(row.Availability == UsageAvailability.Unknown);
                row.SetUsage(new AccountUsage { Weekly = new UsageWindow { RemainingPercent = 0 }, FetchedAt = DateTimeOffset.UtcNow });
                Check(row.Availability == UsageAvailability.Exhausted);
                row.BeginUsage();
                Check(row.IsUsageRefreshing && row.Availability == UsageAvailability.Unknown);
                row.SetUsage(new AccountUsage { Weekly = new UsageWindow { RemainingPercent = 25 }, FetchedAt = DateTimeOffset.UtcNow });
                Check(!row.IsUsageRefreshing && row.Availability == UsageAvailability.Available);
                row.Usage.FetchedAt = DateTimeOffset.UtcNow.AddMinutes(-2);
                Check(row.Availability == UsageAvailability.Unknown);
                row.UsageFailed("Synthetic cancellation");
                Check(row.Usage == null && !row.IsUsageRefreshing);
            });
            test("Daily budget alert stays inert in demo mode and recognizes only an active synthetic pause", delegate
            {
                var view = new MainView(true);
                try
                {
                    var status = (TextBlock)view.Window.FindName("BudgetStatus");
                    var allow = Button(view, "BudgetAllow");
                    Check(status.Text == "預算狀態僅在實際使用時顯示。");
                    Check(allow.Visibility == Visibility.Collapsed);

                    var flags = BindingFlags.Instance | BindingFlags.NonPublic;
                    var budgetAccounts = typeof(MainView).GetField("budgetAccounts", flags);
                    string today = "2026-12-11";
                    typeof(MainView).GetField("budgetActiveDay", BindingFlags.Instance | BindingFlags.NonPublic).SetValue(view, today);
                    budgetAccounts.SetValue(view, new[]
                    {
                        new BudgetAccount { Account = "synthetic-secondary", Role = "secondary", Day = today, Paused = true },
                        new BudgetAccount { Account = "synthetic-override", Role = "secondary", Day = today, Paused = true, Override = true },
                        new BudgetAccount { Account = "synthetic-yesterday", Role = "secondary", Day = "2026-12-10", Paused = true }
                    });
                    var isPaused = typeof(MainView).GetMethod("IsBudgetSecondaryPaused", flags);
                    Check((bool)isPaused.Invoke(view, new object[] { "synthetic-secondary" }));
                    Check(!(bool)isPaused.Invoke(view, new object[] { "synthetic-override" }));
                    Check(!(bool)isPaused.Invoke(view, new object[] { "synthetic-yesterday" }));
                }
                finally { view.Window.Close(); }
            });
        }
    }
}
