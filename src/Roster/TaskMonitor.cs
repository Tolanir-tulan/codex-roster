using System;
using System.Collections.ObjectModel;
using System.ComponentModel;
using System.Globalization;
using System.Linq;
using System.Threading;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using System.Windows.Threading;

namespace CodexAccountSwitcher
{
    public sealed class BridgeTask
    {
        public string task_id { get; set; }
        public string task_name { get; set; }
        public string agent_id { get; set; }
        public string provider { get; set; }
        public string status { get; set; }
        public string progress { get; set; }
        public bool cancel_requested { get; set; }
        public string error_summary { get; set; }
        public double created_at { get; set; }
        public double? started_at { get; set; }
        public double? ended_at { get; set; }
        public double elapsed_seconds { get; set; }
        public string requested_model { get; set; }
        public string requested_reasoning_effort { get; set; }
        public string actual_model { get; set; }
        public string actual_reasoning_effort { get; set; }
        public string actual_source { get; set; }

    }

    // Stable identity for the WPF item container. Only the underlying sample
    // changes when the service returns a new ordering or progress report.
    public sealed class TaskEntry : INotifyPropertyChanged
    {
        private BridgeTask sample;
        internal TaskEntry(BridgeTask sample) { this.sample = sample; }
        public event PropertyChangedEventHandler PropertyChanged;
        internal void Update(BridgeTask next)
        {
            sample = next;
            var handler = PropertyChanged;
            if (handler != null) handler(this, new PropertyChangedEventArgs(null));
        }
        public string Id { get { return sample.task_id; } }
        public string Title { get { return String.IsNullOrWhiteSpace(sample.task_name) ? "未命名任務" : sample.task_name; } }
        public string Source { get { return (sample.provider ?? "未知服務") + "  ·  " + sample.agent_id; } }
        public string Progress { get { return sample.progress; } }
        public string Error { get { return sample.error_summary; } }
        public string Requested { get { return ModelReport(sample.requested_model, sample.requested_reasoning_effort, "未指定"); } }
        public string Actual
        {
            get { return ModelReport(sample.actual_model, sample.actual_reasoning_effort, "未回報") +
                (sample.actual_source == "turn_context" ? "（本輪執行紀錄）" : ""); }
        }
        public string Times
        {
            get { return "建立　" + TaskTime(sample.created_at) + "\n開始　" + TaskTime(sample.started_at) +
                "\n結束　" + TaskTime(sample.ended_at) + "\n" + (sample.started_at.HasValue ? "執行" : "等待") +
                "　" + Math.Max(0, sample.elapsed_seconds).ToString("N0") + " 秒"; }
        }
        public Brush StateColor
        {
            get
            {
                switch (sample.status)
                {
                    case "running": return RosterTheme.Primary;
                    case "completed": return RosterTheme.Success;
                    case "failed": case "timed_out": case "interrupted": return RosterTheme.Warning;
                    default: return RosterTheme.Muted;
                }
            }
        }
        internal bool CanCancel { get { return !sample.cancel_requested && (sample.status == "running" || sample.status == "queued"); } }
        public string State
        {
            get
            {
                switch (sample.status)
                {
                    case "queued": return sample.cancel_requested ? "取消中" : "排隊中";
                    case "running": return sample.cancel_requested ? "取消中" : "執行中";
                    case "completed": return "已完成";
                    case "failed": return "失敗";
                    case "cancelled": return "已取消";
                    case "timed_out": return "逾時";
                    case "interrupted": return "已中斷";
                    default: return "狀態未知";
                }
            }
        }
        private static string ModelReport(string model, string effort, string missing)
        {
            return (String.IsNullOrWhiteSpace(model) ? missing : model == "automatic" ? "自動" : model) + " · " +
                (String.IsNullOrWhiteSpace(effort) ? missing : effort == "automatic" ? "自動" : effort);
        }
        private static string TaskTime(double? seconds)
        {
            if (!seconds.HasValue || Double.IsNaN(seconds.Value) || seconds < -62135596800 || seconds >= 253402300800) return "—";
            return DateTimeOffset.FromUnixTimeSeconds((long)seconds.Value).ToLocalTime()
                .ToString("yyyy/MM/dd HH:mm:ss", CultureInfo.InvariantCulture);
        }
    }

    internal sealed class TaskHistory
    {
        internal readonly ObservableCollection<TaskEntry> Items = new ObservableCollection<TaskEntry>();
        internal string Confirmation { get; private set; }
        internal bool Current { get; private set; }
        internal string Summary { get; private set; }

        internal void Replace(BridgeTask[] tasks)
        {
            if (tasks == null || tasks.Length > 100 || tasks.Any(t => t == null || !BridgeQuotaReader.IsTaskId(t.task_id)) ||
                tasks.Select(t => t.task_id).Distinct().Count() != tasks.Length) throw new ArgumentException();
            var existing = Items.ToDictionary(item => item.Id);
            for (int i = 0; i < tasks.Length; i++)
            {
                var task = tasks[i];
                TaskEntry entry;
                if (!existing.TryGetValue(task.task_id, out entry)) Items.Insert(i, new TaskEntry(task));
                else
                {
                    if (Items[i] != entry) Items.Move(Items.IndexOf(entry), i);
                    entry.Update(task);
                }
            }
            while (Items.Count > tasks.Length) Items.RemoveAt(Items.Count - 1);
            if (!Items.Any(t => t.Id == Confirmation && t.CanCancel)) Confirmation = null;
            Current = true;
            Summary = tasks.Length == 0 ? "尚無任務紀錄。" :
                "近期 " + tasks.Length + " 筆　·　執行中 " + tasks.Count(t => t.status == "running") +
                "　·　排隊中 " + tasks.Count(t => t.status == "queued");
        }

        internal void Invalidate() { Current = false; Confirmation = null; }
        internal void Dismiss() { Confirmation = null; }
        internal bool CanCancel(TaskEntry selected)
        {
            return Current && selected != null && selected.CanCancel && Items.Contains(selected);
        }

        // Return the complete ID only on a second press for the same live task.
        internal string RequestCancel(TaskEntry selected)
        {
            if (!CanCancel(selected)) { Confirmation = null; return null; }
            if (Confirmation != selected.Id) { Confirmation = selected.Id; return null; }
            Confirmation = null;
            return selected.Id;
        }
    }

    internal sealed class TaskMonitor
    {
        internal readonly TaskHistory History = new TaskHistory();
        private readonly DispatcherTimer timer = new DispatcherTimer { Interval = TimeSpan.FromSeconds(5) };
        private readonly Func<CancellationToken, string, Task<string>> read;
        private readonly ListBox list;
        private readonly TextBlock summary, notice;
        private readonly Button cancel, keep, refresh;
        private readonly FrameworkElement details;
        private CancellationTokenSource request;
        private bool active;
        internal bool Scheduled { get { return timer.IsEnabled; } }

        internal TaskMonitor(Window window, Func<CancellationToken, string, Task<string>> read)
        {
            this.read = read;
            list = (ListBox)window.FindName("TaskList");
            details = (FrameworkElement)window.FindName("TaskDetails");
            summary = (TextBlock)window.FindName("TaskSummary");
            notice = (TextBlock)window.FindName("TaskNotice");
            cancel = (Button)window.FindName("CancelTask");
            keep = (Button)window.FindName("KeepTask");
            refresh = (Button)window.FindName("TaskRefresh");
            list.ItemsSource = History.Items;
            var scroll = (ScrollViewer)window.FindName("TaskDetailsScroll");
            list.SelectionChanged += delegate {
                History.Dismiss();
                scroll.ScrollToTop();
                PresentSelection();
            };
            keep.Click += delegate { History.Dismiss(); PresentSelection(); cancel.Focus(); };
            cancel.Click += delegate {
                if (request != null) return;
                var id = History.RequestCancel(list.SelectedItem as TaskEntry);
                PresentSelection();
                if (id != null) Refresh(id);
            };
            timer.Tick += delegate { Refresh(); };
            refresh.Click += delegate { Refresh(); };
            refresh.IsEnabled = read != null;
            if (read == null) summary.Text = "示範模式未連線。";
            PresentSelection();
        }

        internal void SetActive(bool visible)
        {
            if (active == visible) return;
            active = visible;
            if (active)
            {
                if (read != null) Refresh();
                return;
            }
            timer.Stop();
            History.Invalidate();
            if (request != null) request.Cancel();
            PresentSelection();
        }

        private async void Refresh(string cancelId = null)
        {
            if (!active || read == null || request != null) return;
            timer.Stop();
            var current = request = new CancellationTokenSource();
            refresh.IsEnabled = cancel.IsEnabled = false;
            if (cancelId != null) notice.Text = "正在要求取消 " + cancelId + "…";
            else if (!History.Current) notice.Text = "正在更新任務…";
            try
            {
                string raw = await read(current.Token, cancelId);
                if (!current.IsCancellationRequested) Bind(Json.Decode<BridgeTask[]>(raw));
            }
            catch
            {
                if (current.IsCancellationRequested) return;
                History.Invalidate();
                notice.Text = (cancelId == null ? "無法更新任務。" : "無法確認取消結果。") +
                    (History.Items.Count == 0 ? "" : "目前顯示上次紀錄。") + "稍後自動重試。";
                PresentSelection();
            }
            finally
            {
                bool cancelled = current.IsCancellationRequested;
                request = null;
                current.Dispose();
                refresh.IsEnabled = cancel.IsEnabled = true;
                // A rapid return while a cancelled read was draining still
                // deserves one fresh read. Never overlap two requests.
                if (active && cancelled) Refresh();
                else if (active) timer.Start();
            }
        }

        internal void Bind(BridgeTask[] tasks)
        {
            History.Replace(tasks);
            if (list.SelectedItem == null && History.Items.Count != 0) list.SelectedIndex = 0;
            summary.Text = History.Summary;
            notice.Text = "";
            PresentSelection();
        }

        private void PresentSelection()
        {
            var selected = list.SelectedItem as TaskEntry;
            details.Visibility = selected == null ? Visibility.Collapsed : Visibility.Visible;
            details.DataContext = selected;
            cancel.Visibility = History.CanCancel(selected) ? Visibility.Visible : Visibility.Collapsed;
            keep.Visibility = History.Confirmation == null ? Visibility.Collapsed : Visibility.Visible;
            if (selected != null)
                cancel.Content = (History.Confirmation == null ? "取消任務 " : "確認取消 ") + selected.Id.Substring(0, 8);
        }
    }
}
