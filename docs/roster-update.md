# Windows Roster 更新契約

## 正式版號政策

以上一個正式版為基準。先將 `origin` 最新正式標籤去掉開頭的 `v`，與線上 `https://codexroster.tolanir.com/latest.json` 的 `version` 核對。若不一致，暫停發行並查明原因，不覆寫任一方。僅修改文件、測試或內部實作時，不自動發版或加標籤。

採用 `vA.B.C`，每次發行按影響最高的一級遞增一次。使用者明確指定的版號優先，但仍須是未使用過、按三段數字比較高於前版的有效版號。以下均從 `v2.0.0` 起算。

- **A** 加一，B、C 歸零。使用流程、設定或資料、CLI、Bridge 或更新器有不相容變更，或明確指定為重大里程碑，升至 `v3.0.0`。
- **B** 加一，C 歸零。新增使用者可見功能或顯著改善操作流程，且向下相容，升至 `v2.1.0`。
- **C** 加一。相容且未新增功能的修正、樣式或文案調整、效能改善、相依套件或安全性維護，升至 `v2.0.1`。

## 維護者發行步驟

使用 Windows x64、.NET Framework 4.8、Windows PowerShell 5.1、Git 和 Python 3.11 以上 x64。在專案根目錄操作。建置與本機驗證全程離線。部署另需 npm、受權的 Cloudflare 環境及該網域管理權限。

### 僅首次建立發行身分

先提交發行工具並確認工作樹乾淨。在指定的發行機器與 Windows 使用者下執行一次。

```powershell
py -3 -I scripts/release.py init-key
git add -- release-public-key.xml
git diff --cached -- release-public-key.xml
git commit -m "chore(release): pin Roster update public key"
```

工具新建 3072 位元 RSA 金鑰。私鑰只以 CurrentUser DPAPI 密文存入 `%LOCALAPPDATA%\CodexRosterPublisher\signing.dpapi`，不寫入專案。只提交包含 Modulus 和 Exponent 的 RSAKeyValue 公鑰。已有公鑰或發行者目錄時拒絕初始化。請妥善保護發行機器和使用者設定檔。遺失金鑰時停止發行，另行安排信任遷移，勿刪除目錄重建。舊客戶端無法信任新金鑰。

### 每版建置與驗證

1. 同步更新 `build.ps1` 和 `Codex帳號切換器.cmd` 的 `release\vA.B.C`、`README.md` 及版本測試（`tests/test_roster_release.py`、`tests/test_roster_setup.py`）。建置時內嵌的 `RosterVersion.txt` 和 `latest.json` 的 `version` 均用不帶 `v` 的 `A.B.C`，ZIP 命名為 `CodexRoster-A.B.C.zip`。
2. 審查 Bridge 模組和範本，確認目前在 `main`，發行提交已通過測試且工作樹乾淨。將舊 `dist` 封存到專案外，工具拒絕覆蓋。
3. 將下例的 `A.B.C` 換成當版版號，每步成功才繼續。工具拒絕未提交的變更，以 `git archive` 固定 HEAD 快照並從中執行 `build.ps1`。僅用既有私鑰，公鑰必須符合該提交。

```powershell
$version = 'A.B.C'
$releaseCommit = git rev-parse --verify HEAD
py -3 -I scripts/release.py package
py -3 -I scripts/release.py smoke
Get-ChildItem -Force .\dist
Get-FileHash ".\dist\CodexRoster-$version.zip" -Algorithm SHA256
```

打包已內建 smoke。單獨執行 smoke 可在相同提交重新建置，無需私鑰。它核對發布目錄與 ZIP 檔名清單，再載入剛建置的 CodexRoster.exe，以內嵌公鑰呼叫實際 RosterUpdate.Verify 和 Install，模擬從 0.0.0 更新至目標版，在臨時目錄檢查 current.txt 和解壓後的 RosterVersion.txt。它不會開啟桌面程式或更動使用者安裝。若驗證失敗，停止部署並檢查錯誤。

### 標記並推送正式版

簽章套件通過 smoke 後，每版都在同一筆發行提交建立附註標籤（annotated tag），方便在 GitHub Desktop 辨識，例如 `22663ac` 上的 `v2.0.0`。確認本機與 `origin` 均無同名標籤，再於同一個 PowerShell 工作階段執行。不得移動或強制覆寫標籤。

```powershell
if ($version -cne (Get-Content -Raw .\dist\latest.json | ConvertFrom-Json).version) { throw 'Version mismatch' }
if ($releaseCommit -cne (git rev-parse --verify refs/heads/main)) { throw 'Check main' }
$tag = "v$version"
git tag -a $tag $releaseCommit -m "Roster $tag"
if ($LASTEXITCODE -ne 0) { throw 'Tag failed' }
git push --atomic origin main "refs/tags/$tag"
if ($LASTEXITCODE -ne 0) { throw 'Push failed' }
git ls-remote --tags origin "refs/tags/$tag" "refs/tags/$tag^{}"
```

確認遠端 `refs/tags/vA.B.C^{}` 解參照後的提交 SHA 等於 `$releaseCommit`，才部署剛驗證的同一份 `dist`，不可重新打包。

### 部署靜態網站

核對 dist 僅有 index.html、RosterIcon.ico、_headers、latest.json 和當版 ZIP，並核對頁面 SHA-256。Worker 靜態單檔上限為 25 MiB。確認使用指定的 Cloudflare 帳戶，從根目錄執行以下唯一的部署步驟，網站和 ZIP、清單一起發布。

```powershell
npx --yes wrangler@4.157.0 deploy --config deploy/wrangler.jsonc
```

獨立 Worker 名稱為 codexroster，僅綁定 codexroster.tolanir.com 自訂網域，停用 workers.dev 和預覽網址。部署後確認根頁顯示正確版本、兩個下載端點直接回應 200、latest.json 回應含 Cache-Control: no-store，並核對線上與本機的清單及 ZIP SHA-256。再用前一正式版的更新器驗證線上清單與 ZIP，在隔離環境試裝並確認 `current.txt` 與 `RosterVersion.txt` 均為新版。保留該次提交與發布物以便稽核。

## 更新契約

- 未內嵌公鑰的開發版不檢查更新，也不轉向已安裝版本。
- 固定使用 `https://codexroster.tolanir.com/`，兩個 GET 均須直接回應 200。同步發布 `CodexRoster-A.B.C.zip` 和 UTF-8 無 BOM 的 `latest.json`。相同版本不可重發替換。
- JSON 欄位為 `version`（三段十進位，不帶 v、前導零或後綴）、`sha256`（ZIP 的小寫十六進位 SHA-256）、`size`（ZIP 位元組整數）、`signature`（Base64）。以 RSA PKCS#1 v1.5 SHA-256 簽署前三個值組成的 UTF-8 位元組，依序為版本、雜湊、十進位大小，兩處間隔各一個 LF，末尾無換行。
- 清單最多 16 KiB，ZIP 最多 128 MiB、4096 個項目、解壓總量 512 MiB。使用 Windows 合法的相對路徑，避免短檔名別名、連結、重複項目及過長路徑。
- ZIP 根層直接放四個 EXE 及各自 .config、desktop-start.ps1、VSIX、RosterVersion.txt、Setup-Roster.cmd、bridge_cli.py、pyproject.toml 及 docs/roster-setup.md。Bridge 僅收錄 Git 追蹤的 ai_bridge/ 與 ai_bridge/providers/ 直屬 Python 模組、agents.example.toml 和 providers/gemini-settings.json。禁止加入其他源碼、帳戶、機密、虛擬環境和測試輸出。更新器檢查 RosterUpdate.Required，不執行安裝腳本或重新註冊。

## 安裝、捷徑與 Bridge

首次依[設定指南](roster-setup.md)解壓縮並雙擊 Setup-Roster.cmd。初裝直接使用解壓縮的資料夾，不建立 current.txt 或 .venv。WPF 使用 `%LOCALAPPDATA%\CodexRoster\bridge-python.txt` 記錄的 Python 與當版同層的 bridge_cli.py。保留原資料夾，日常捷徑直接指向其中含公鑰的 CodexRoster.exe，不帶參數。正常啟動會轉到指標指定的較新版。

更新以 `%LOCALAPPDATA%\CodexRoster` 為根目錄。更新僅在確認後下載，先驗證整包，再在 versions 中暫存解壓並改名，最後原子替換 current.txt。Roster 關閉並釋放單例後以 `--updated` 啟動新版，該次略過桌面自動接管。若新版未能啟動，可直接以 `--current` 啟動保留的舊版，略過轉向。此參數不應寫入日常捷徑。

自 1.7.0 起，只有可攜版的 `bridge_cli.py serve` 會讀取同層 RosterVersion.txt，依數字比較 current.txt，僅轉入 versions 下標記相符的較新版。指標為無換行的三段 ASCII 版本號。遇到不合法路徑、連結、缺檔或載入例外時沿用原版。原始碼 checkout 不包含此根層標記。已啟動的服務保持原狀。Python 呼叫 Roster CLI 直接使用同包 EXE，CLI 模式不轉向。
