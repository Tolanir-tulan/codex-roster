using System;
using System.ComponentModel;
using System.Linq;
using System.Threading;
using System.Windows;
using System.Windows.Media;
using System.Windows.Controls;

namespace CodexAccountSwitcher
{
    // Roles reflect the last confirmed profiles. Dropdown drafts and local
    // desktop login are independent of the effective dispatch identities.
    internal sealed class AccountRoles
    {
        private readonly string primary, secondary;

        internal AccountRoles(string primary, string secondary)
        {
            this.primary = primary;
            this.secondary = secondary;
        }

        internal string Label(string id)
        {
            if (String.IsNullOrEmpty(id)) return "";
            if (String.Equals(id, primary, StringComparison.OrdinalIgnoreCase)) return "主 Codex";
            if (String.Equals(id, secondary, StringComparison.OrdinalIgnoreCase)) return "副 Codex";
            return "";
        }

        internal AccountCard Apply(AccountRow[] saved, QuotaCard[] others)
        {
            AccountCard editor = null;
            foreach (var row in saved)
            {
                row.SetRole(Label(row.CodexId));
                if (row.Role == "副 Codex") editor = row;
            }
            foreach (var card in others)
            {
                card.SetRole(Label(card.CodexId));
                if (editor == null && card.Role == "副 Codex") editor = card;
            }
            return editor;
        }
    }

    public abstract class AccountCard : INotifyPropertyChanged
    {
        public event PropertyChangedEventHandler PropertyChanged;
        protected void NotifyPropertyChanged(string name)
        {
            var handler = PropertyChanged; if (handler != null) handler(this, new PropertyChangedEventArgs(name));
        }

        [System.Web.Script.Serialization.ScriptIgnore]
        public string Role { get; private set; }
        internal void SetRole(string value)
        {
            if (Role == value) return;
            Role = value;
            NotifyPropertyChanged("Role");
        }

        internal abstract string CodexId { get; }
        [System.Web.Script.Serialization.ScriptIgnore]
        public bool? NotificationsEnabled { get; private set; }
        internal void SetNotifications(bool? enabled)
        {
            if (NotificationsEnabled == enabled) return;
            NotificationsEnabled = enabled;
            NotifyPropertyChanged("NotificationsEnabled");
        }

        [System.Web.Script.Serialization.ScriptIgnore]
        public FrameworkElement SecondarySettings { get; private set; }
        internal void SetSecondarySettings(FrameworkElement settings)
        {
            SecondarySettings = settings;
            NotifyPropertyChanged("SecondarySettings");
        }
    }

    public sealed class AccountRow : AccountCard
    {
        public static readonly TimeSpan UsageMaxAge = TimeSpan.FromMinutes(1);
        public Account Account { get; set; }
        internal override string CodexId { get { return Account.PendingLogin ? null : Account.Id; } }
        public int Priority { get; set; }
        public string PriorityText { get { return "優先 " + Priority; } }
        public string Name { get { return Account.DisplayName; } }
        public string Initial { get { return System.Globalization.StringInfo.GetNextTextElement(Name).ToUpperInvariant(); } }
        public string Detail
        {
            get
            {
                return (Name == Account.Email ? Account.Plan.ToUpperInvariant() : Account.Detail) +
                    "  ·  " + Account.WorkspaceDisplay;
            }
        }
        public string Saved { get { return "儲存於 " + Account.SavedAt; } }
        public string Status { get; set; }
        public AccountUsage Usage { get; private set; }
        // Exception.Message supplies a framework diagnostic when constructed with null.
        private static readonly string MissingUserErrorMessage = new UserError(null).Message;
        private string usageNote = "尚未查詢額度";
        private bool signInRequired;
        private bool Expired { get { return Usage != null && !Usage.IsFresh(DateTimeOffset.UtcNow, UsageMaxAge); } }
        public string UsageNote
        {
            get
            {
                if (IsUsageRefreshing || !Expired) return usageNote;
                return "上次資料已過期 · 更新於 " + Usage.FetchedAt.ToLocalTime().ToString("HH:mm:ss");
            }
        }
        internal CancellationTokenSource BackgroundRead;
        private DateTimeOffset retryAfter;
        internal bool DueForRefresh(DateTimeOffset now)
        {
            return BackgroundRead == null && !IsUsageRefreshing && now >= retryAfter &&
                (Usage == null || !Usage.IsFresh(now, UsageMaxAge - TimeSpan.FromSeconds(20)));
        }
        public bool IsUsageRefreshing { get; private set; }
        public UsageAvailability Availability
        { get { return Usage == null || IsUsageRefreshing ? UsageAvailability.Unknown : Usage.GetAvailability(DateTimeOffset.UtcNow, UsageMaxAge); } }
        public string AvailabilityText
        {
            get
            {
                if (IsUsageRefreshing) return "查詢中";
                if (signInRequired) return "需要重新登入";
                return Availability == UsageAvailability.Available ? "額度可用" :
                    Availability == UsageAvailability.Exhausted ? "額度已用完" : "狀態未知 · 請更新額度";
            }
        }
        public Brush AvailabilityBrush
        {
            get
            {
                if (signInRequired && !IsUsageRefreshing) return RosterTheme.Warning;
                return Availability == UsageAvailability.Available ? RosterTheme.Success :
                    Availability == UsageAvailability.Exhausted ? RosterTheme.Warning : RosterTheme.Muted;
            }
        }
        public bool FiveHourAvailable { get { return Usage != null && Usage.FiveHour != null && Usage.FiveHour.RemainingPercent.HasValue; } }
        public bool WeeklyAvailable { get { return Usage != null && Usage.Weekly != null && Usage.Weekly.RemainingPercent.HasValue; } }
        public double FiveHourValue { get { return FiveHourAvailable ? Usage.FiveHour.RemainingPercent.Value : 0; } }
        public double WeeklyValue { get { return WeeklyAvailable ? Usage.Weekly.RemainingPercent.Value : 0; } }
        public string FiveHourText { get { return FiveHourAvailable ? "剩餘 " + FiveHourValue.ToString("0.#") + "%" : Usage == null ? "—" : Usage.FiveHour == null ? "未提供" : "資料異常"; } }
        public string WeeklyText { get { return WeeklyAvailable ? "剩餘 " + WeeklyValue.ToString("0.#") + "%" : Usage == null ? "—" : Usage.Weekly == null ? "未提供" : "資料異常"; } }
        public string FiveHourReset { get { return ResetText(Usage == null ? null : Usage.FiveHour); } }
        public string WeeklyReset { get { return ResetText(Usage == null ? null : Usage.Weekly); } }
        private static string ResetText(UsageWindow window)
        {
            if (window == null) return "";
            if (!window.ResetsAt.HasValue) return "重設時間未提供";
            if (window.ResetsAt.Value <= DateTimeOffset.UtcNow) return "已到重設時間，請更新額度";
            return window.ResetsAt.Value.ToLocalTime().ToString("MM/dd HH:mm") + " 重設（本機時間）";
        }
        // Expiry is time-dependent, but a clock tick needn't invalidate the
        // editor, model dropdowns and every label on every visible account.
        private bool stale;
        internal void CheckExpiry()
        {
            if (stale != (Usage == null || IsUsageRefreshing || Expired)) Notify();
        }
        public void Notify()
        {
            stale = Usage == null || IsUsageRefreshing || Expired;
            if (Lines != null && Lines.Any(line => line.Stale != stale))
                Lines = Lines.Select(line => line.WithStale(stale)).ToArray();
            NotifyPropertyChanged(null);
        }
        public QuotaLine[] Lines { get; private set; }
        internal Action<QuotaLine> PrepareLine;
        internal void UpdateLines()
        {
            Lines = Account == null ? new QuotaLine[0] : QuotaCard.FromAccount(Account, Status, Usage, UsageNote).Lines;
            foreach (var line in Lines)
            {
                line.Title = Name + " · " + line.Label;
                if (PrepareLine != null) PrepareLine(line);
            }
            Notify();
        }
        public void BeginUsage()
        {
            if (BackgroundRead != null) BackgroundRead.Cancel();
            IsUsageRefreshing = true;
            usageNote = Usage == null ? "正在查詢…" : "正在更新…（目前顯示上次資料）";
            Notify();
        }
        public void SetUsage(AccountUsage usage)
        {
            Usage = usage;
            IsUsageRefreshing = false;
            signInRequired = false;
            var now = DateTimeOffset.UtcNow;
            retryAfter = usage.IsFresh(now, UsageMaxAge) ? default(DateTimeOffset) : now.AddSeconds(30);
            usageNote = (usage.HasMalformedData ? "額度資料異常 · " : usage.FiveHour == null && usage.Weekly == null ? "服務未提供這兩種上限 · " : usage.FiveHour == null && usage.Weekly != null ? "依每週額度判斷 · " : "") + "更新於 " + usage.FetchedAt.ToLocalTime().ToString("HH:mm:ss");
            UpdateLines();
        }
        internal void UsageFailed(Exception error, CancellationToken token)
        {
            bool canceled = token.IsCancellationRequested || error is OperationCanceledException;
            var userError = canceled ? null : error as UserError;
            string message = userError == null ? null : userError.Message;
            if (!canceled && (String.IsNullOrWhiteSpace(message) || message == MissingUserErrorMessage || message == UsageSession.Unavailable))
                message = signInRequired ? null : UsageSession.Unavailable;
            SetUsageFailure(message, canceled);
        }
        public void UsageFailed(string message)
        {
            SetUsageFailure(message, false);
        }
        private void SetUsageFailure(string message, bool canceled)
        {
            IsUsageRefreshing = false;
            Usage = null;
            retryAfter = DateTimeOffset.UtcNow.AddSeconds(30);
            // An inconclusive retry cannot invalidate the previous sign-in instructions.
            bool hasReason = !String.IsNullOrWhiteSpace(message) && message != MissingUserErrorMessage;
            if (hasReason) signInRequired = message == UsageSession.SignInRequired;
            if (signInRequired) message = "請按「＋ 新增帳號」，重新登入同一帳號並選擇同一工作區，再更新額度。";
            else if (!hasReason) message = canceled ? "查詢已取消，請重新更新額度。" : "暫時無法查詢，請稍後重試。";
            usageNote = message + (Lines != null && Lines.Length > 0 ? "（上次資料，已過期）" : "");
            Notify();
        }
    }

    public sealed partial class MainView
    {
        private AccountRoles roles = new AccountRoles(null, null);
        private AccountCard secondaryCard;
        private Border secondarySettings;

        private void SetCodexRoles(string primary, string secondary)
        {
            if (String.IsNullOrEmpty(primary) && current != null) primary = current.Id;
            roles = new AccountRoles(primary, secondary);
            PlaceSecondarySettings();
        }

        private void DetachSecondarySettings()
        {
            if (secondaryCard != null) secondaryCard.SetSecondarySettings(null);
            secondaryCard = null;
        }

        private void PlaceSecondarySettings()
        {
            AccountCard card = roles.Apply(List.Items.Cast<AccountRow>().ToArray(), quotaCards);
            SyncNotificationSwitches();
            // Release the old presenter before moving the same editor, including its unsaved selections.
            if (secondaryCard != card) DetachSecondarySettings();
            Element<ContentPresenter>("SecondaryFallbackContent").Content = card == null ? secondarySettings : null;
            Element<Border>("SecondaryFallback").Visibility = card == null ? Visibility.Visible : Visibility.Collapsed;
            if (card == null || card == secondaryCard) return;
            secondaryCard = card;
            card.SetSecondarySettings(secondarySettings);
        }
    }
}
