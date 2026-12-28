# TikTok Auto Boost — Windows PC (CLI + Telegram bot + hàng đợi)

Bộ tool buff TikTok chạy trên **PC Windows** (cũng chạy được Linux/Termux), gồm CLI có dashboard Rich, bot Telegram nhiều người dùng và hàng đợi đơn đa luồng. Bản hiện tại: **v8 (`direct-process-v8`)** — gọi thẳng `/api/process` để tiết kiệm 1 lần giải Turnstile (chỉ fallback `/api/search` khi server đòi vé), giải Turnstile và gửi nhiều account song song theo `worker_threads`/`solver_pool`, quota 10 lượt/ngày theo từng acc được buff, quỹ quota thưởng cộng dồn không reset cho admin/ref, admin có nút chặn/xóa đơn/giảm quota, tự giải Cloudflare Turnstile bằng Chrome cục bộ.

![Màn hình trạng thái admin](preview_admin_status.png)

> **Bảo mật:** repo không chứa `config.json` thật và không chứa token bot. `config.json`, `.env` đã nằm trong `.gitignore`; khi cài đặt hãy chép `config.example.json` thành `config.json` rồi tự điền token lấy từ @BotFather và `admin_ids` của bạn.

## Thành phần

- `tiktok_auto_boost.py` — tool CLI gốc: Rich dashboard, tự nhận diện `@username`/link video, 2 nguồn `tikfollowers.com` + `tikfames.com`, gọi thẳng `/api/process`, tự giải Cloudflare Turnstile (có `--solver-pool` cho nhiều Chrome song song), lưu `tik_state.json`, xuất CSV.
- `order_engine.py` — hàng đợi đơn chạy **đa luồng** (`worker_threads`, mặc định 2 worker, `config.example.json` gợi ý 4; mỗi mục một đơn, đơn cùng account không bao giờ chạy chồng nhau, đơn đang chờ cooldown được xếp lại nhường lượt), lưu bền trong `orders.json`; quản lý quota ngày + quỹ quota thưởng cộng dồn (`quota_bonus`) và sổ theo dõi account.
- `telegram_bot.py` — bot Telegram (long polling, chỉ dùng thư viện chuẩn + các gói trong `requirements.txt`): đặt đơn trực tiếp/treo, trạng thái khách/admin, quota/ref, nút admin chặn/xóa đơn/giảm quota.
- `config.example.json` — mẫu cấu hình (không chứa token thật); `install.bat`, `run_bot.bat`, `run_cli.bat` — script cài đặt và chạy trên Windows.
- `requirements.txt` — phụ thuộc Python (`curl_cffi`, `rich`, `websocket-client`).
- `donate_qr.jpg` — ảnh QR ngân hàng cho nút «lý cà phê».
- `preview_admin_status.png` — ảnh minh họa màn hình trạng thái admin.
- `tik_followers.json` — dữ liệu đo follow hiện có của CLI (cache theo username); `orders.json`/`accounts.json` là dữ liệu runtime của bot và tự tạo khi chạy (không có sẵn trong repo này).
- `tiktok_auto_boost_windows.zip` — bản đóng gói đầy đủ để mang sang máy Windows.

## 1. Cài đặt trên Windows

1. Cài **Python 3.11–3.13 (64-bit)** từ python.org, nhớ tích **“Add python.exe to PATH”**.
2. Cài sẵn **Google Chrome, Chromium hoặc Microsoft Edge** (bản desktop) — dùng để giải Turnstile miễn phí. Bot/tool tự tìm Chrome/Edge ở các thư mục cài mặc định và cả trong registry `App Paths`; nếu cài ở nơi khác thì đặt `chromium_bin` trong `config.json` (bot) hoặc `--chromium-bin "..."` (CLI).
3. Giải nén ZIP, chạy `install.bat` (cài `requirements.txt` và tạo `config.json` từ `config.example.json`). Gói giao diện terminal là **`rich`** — cài thủ công bằng `pip install rich` (hoặc `pip install -r requirements.txt`, bản `rich>=15.0.0` đã có trong đó).
4. Mở `config.json`:
   - `telegram_bot_token`: token lấy từ **@BotFather** trên Telegram.
   - `admin_ids`: Telegram ID của bạn (dạng số). Chưa biết thì chạy bot trước, nhắn `/whoami`, bot sẽ báo ID; sau đó điền vào và khởi động lại bot.
   - Các mục còn lại để mặc định là dùng được: `provider: "all"` (TF + FM), `solver: "auto"`, `cooldown: 900` (giây, chỉ là mốc dự phòng khi API không trả `next_at`), `worker_threads` (số luồng xử lý đơn, 1–16; mặc định trong code là 2, file mẫu gợi ý 4 khi có nhiều account khác nhau), `solver_pool` (số tiến trình Chrome độc lập để giải Turnstile song song, 1–4; mặc định 2).
5. Chạy `run_bot.bat`. Mở Telegram, nhắn `/start` cho bot.

Có thể cấu hình bằng biến môi trường thay cho `config.json`: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ADMIN_IDS` (cách nhau dấu phẩy), `BOT_SOLVER`, `BOT_CHROMIUM_BIN`, `BOT_PROVIDER`, `BOT_AMOUNT`, `BOT_COOLDOWN`, `BOT_WORKERS` (số worker, 1–16), `BOT_SOLVER_POOL` (số Chrome solver, 1–4), `CAPSOLVER_API_KEY` / `TWOCAPTCHA_API_KEY` (solver trả phí nếu không muốn mở Chrome).

## 2. Vì sao trước đây `--solver chromium` không chạy được trên Windows?

Chromium **chạy được** trên Windows. Lỗi nằm ở cờ `--solver chromium` cũ: nó chỉ có nhánh Linux/Android — bắt buộc phải có thêm **`Xvfb`** (màn hình X ảo) rồi mới mở Chromium headed trong Xvfb đó (`-displayfd`, `DISPLAY`, `--ozone-platform=x11`). Windows không có Xvfb, nên tool dừng ngay từ bước khởi tạo solver với lỗi “không tìm thấy Xvfb” trước khi kịp mở Chrome.

Bản này đã thêm nhánh Windows riêng:

- Windows: tự mở **Chrome/Chromium/Edge headless** (`--headless=new`, profile tạm, CDP) — **ẩn hoàn toàn như agent gọi browser: không cửa sổ, không taskbar**, không cần Xvfb. Nếu Turnstile không qua ở headless (đã đo Chromium 159/Linux: timeout sau 46,3s) thì solver tự khởi động lại headed và đẩy cửa sổ ra ngoài màn hình rồi giải tiếp, đơn không chết vì headless. Đặt `"chromium_hidden": false` trong `config.json` (hoặc `BOT_CHROMIUM_HIDDEN=false`; CLI: `--chromium-visible`) để hiện cửa sổ headed bình thường.
- Linux/Android: giữ nguyên nhánh Xvfb ẩn như cũ.

Nếu trên Windows vẫn báo không tìm thấy trình duyệt: cài Chrome/Edge, hoặc truyền đường dẫn exe chính xác, ví dụ bot: `"chromium_bin": "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe"`, CLI: `--solver chromium --chromium-bin "C:\Program Files\Google\Chrome\Application\chrome.exe"`.

**Giải Turnstile song song bằng `ChromeSolverPool`:** khi solver là `chromium` (kể cả `auto` chọn Chrome cục bộ), bot tạo sẵn `solver_pool` tiến trình `ChromeCdpSolver` độc lập (mặc định 2, tối thiểu 1, tối đa 4), mỗi tiến trình có profile/cửa sổ/CDP riêng — không mở nhiều tab trong cùng một cửa sổ vì tab nền bị trình duyệt throttle/`visibilityState=hidden`. CLI cũng dùng `ChromeSolverPool` khi `--solver chromium` với `--solver-pool N` (mặc định theo `--workers`, tối đa 4; `--solver-pool 1` để chỉ mở 1 Chrome). Mỗi lần giải Turnstile mượn một solver đang rảnh qua `queue.Queue`, xong trả lại trong `finally`; nhờ vậy TF và FM (hoặc nhiều account khác nhau) có thể giải Turnstile đồng thời thay vì chờ chung một Chrome. Khi dừng bot (`Ctrl+C`), cờ `STOP` được bật trước để các vòng chờ CDP thoát nhanh, sau đó toàn bộ solver trong pool được đóng, tiến trình Chrome/Xvfb bị kết thúc sạch, không để tiến trình mồ côi.

**Gọi thẳng `/api/process` (tiết kiệm 1 lần giải Turnstile):** với account/video hợp lệ, tool tự dựng username/aweme_id ở máy (không gọi `/api/search`) rồi POST thẳng `/api/process` kèm 1 token Turnstile. Nếu server trả lỗi cần vé (`bad_ticket`/`ticket_expired`/`missing_ticket` hoặc lỗi 400 có chữ `ticket`/`a74nk`, kể cả `invalid_parameter`) thì mới fallback sang `/api/search` để lấy vé `a74nk` (và username/aweme_id/user_id thật) rồi gọi lại `/api/process` kèm header `x-a74nk`; nếu server báo `human_check` thì request tự giải Turnstile mới và thử lại. Vì vậy đường thuận chỉ tốn 1 lần giải (thay vì search + process = 2 như trước), còn khi fallback thì tốn thêm 2 lần giải cho bước search + process.

**Buff nhiều account cùng lúc:** mỗi request gửi đi có token Turnstile riêng (token chỉ được tái sử dụng khi server trả `x-human-again`), không còn khóa tuần tự toàn bộ request của một provider. Muốn chạy đồng thời N account khác nhau: đặt `worker_threads` (bot) hoặc `--workers` (CLI) ≥ N, và `solver_pool` (bot) hoặc `--solver-pool` (CLI) ≥ N để có đủ N tiến trình Chrome giải Turnstile song song. Nếu worker nhiều hơn solver, request vẫn gửi song song nhưng bước giải Turnstile sẽ xếp hàng chờ tới lượt Chrome rảnh; với solver API (`capsolver`/`2captcha`) không cần `solver_pool`. Đơn cùng một account trong bot vẫn tự xếp hàng chờ nhau, còn account khác nhau chạy song song.

## 3. Dùng bot Telegram

Nút bấm có sẵn: **🔥 buff trực tiếp**, **♻️ treo**, **☕ lý cà phê**, **📊 trạng thái đơn**, **🎁 giới thiệu**, **⛔ dừng** (admin có thêm **🛠 trạng thái admin**, **🚫 chặn**, **🗑 xóa đơn**, **📉 giảm quota**).

**Khi bot được thêm vào group:** bot **không tự trả lời tin nhắn thường** trong group. Bot chỉ trả lời khi được gọi đúng cách — có `@username_bot` trong tin, gõ lệnh `/...` (kể cả `/lenh@username_bot`), hoặc reply vào tin của bot — và câu trả lời vẫn là nhắc nhắn riêng với bot để đặt đơn. Tin của bot khác bị bỏ qua; đặt đơn/hủy đơn/xem trạng thái vẫn làm ở chat riêng với bot.

Cách đặt đơn:

1. Gửi `@username` hoặc link video TikTok (nhiều mục cách nhau bằng khoảng trắng/dấu phẩy; gửi nhiều tin nhắn liên tiếp sẽ cộng dồn vào danh sách nháp). **Gửi sai username thì xóa ngay trong nháp:** `/xoa @username_sai` bỏ đúng mục đó, `/xoa` bỏ hết — cả hai chỉ áp dụng cho danh sách nháp của chính người đang nhắn. Đơn đã tạo mà sai thì `/xoadon <mã đơn>` (đơn đang chạy phải bấm dừng trước); người thường chỉ xóa được đơn của mình, admin xóa được mọi đơn.
2. Bấm **buff trực tiếp** hoặc **treo** → **mỗi @username/link video là một đơn riêng** với số thứ tự liên tiếp (VD gửi 3 mục thì tạo đơn #n, #n+1, #n+2). Cũng có thể gõ thẳng lệnh kèm danh sách: `/bufftructiep @user1 @user2`, `/treo <link video>`. **Chống gửi trùng của chính mình:** @username/link đã có đơn đang chờ/đang chạy của chính người gửi (kể cả khác chế độ) thì không tạo thêm đơn mới mà báo rõ mã đơn sẵn có; người khác gửi cùng mục vẫn tạo đơn bình thường, và đơn đã xong/hủy thì gửi lại được.
3. Hàng đợi chạy **đa luồng** (`worker_threads`, mặc định 2 worker, file mẫu gợi ý 4): đơn đủ điều kiện được các worker nhận theo thứ tự số đơn (FIFO), các đơn khác account có thể buff song song; **đơn cùng account luôn xếp hàng chờ nhau**, không chạy chồng. Các request của cùng một provider cũng chạy song song (mỗi request tự lấy token Turnstile riêng, số lần giải đồng thời tối đa bằng `solver_pool`). **Đơn đang chờ cooldown (wait) không giữ luồng** — nó được xếp lại vào hàng đợi tới **mốc sớm nhất** trong các API còn bật cho account đó (API nào hết cooldown trước thì đơn chạy trước, API còn cooldown bị bỏ qua trong vòng đó, không bắt API đã sẵn sàng chờ API chậm hơn), worker chuyển sang chạy đơn đủ điều kiện khác; hết chờ thì quay lại đúng đơn đó. Khi tạo đơn, xem trạng thái hay bảng terminal, mỗi đơn đang xếp hàng còn có **thời gian dự kiến chờ** (`⏱ Dự kiến chờ` / `⏱ ~...`) tính từ cooldown sớm nhất, `wait_until`, thứ tự đơn, cùng-target, số worker và thời lượng vòng đo được gần đây; đây là ước tính để biết đơn sau phải chờ bao lâu, không phải cam kết từ provider. Đơn «treo» cũng vậy: buff xong một vòng thì **đơn hiện tại chuyển `done` và engine tự tạo đơn treo mới** cho đúng account đó, số thứ tự = **đơn lớn nhất hiện có + 1** (nếu đang có đơn khác chen vào thì số mới vẫn nối tiếp đơn cuối). Đơn mới vẫn là chế độ treo, tiếp tục vòng kế tiếp và mang mốc chờ cooldown; **mỗi vòng buff xong 1 acc trừ 1 quota** (kể cả đơn treo tự sinh), vòng không gửi được gì (lỗi/cooldown/chặn) thì không trừ. Nếu vòng đó không có mốc cooldown API thật (ví dụ cả hai API lỗi mạng), đơn treo mới được hẹn thử lại vòng kế tiếp sau `cooldown` giây (mặc định 900) và vẫn giữ chỗ chờ đúng hẹn; lúc này trạng thái ghi **Chờ thử lại vòng treo …**, cột giờ ghi **hẹn chạy / Hẹn chạy** thay vì báo acc sẵn sàng. Khi cooldown/hẹn giờ đã hết mà đơn còn trong hàng đợi, trạng thái hiển thị **Đang chờ trong hàng đợi** (không giữ dòng chờ cũ). Đơn treo đang chờ không giữ luồng, nên nhiều account treo chạy song song liên tục qua các worker; dừng bằng `/dung <mã đơn>` (kể cả mã đơn cũ trong cùng chuỗi treo) hoặc nút **⛔ dừng** sẽ chặn sinh đơn kế tiếp.

Hai chế độ:

- **Buff trực tiếp**: đọc follower trước → gửi buff một lần ở cả TF + FM → API báo thành công thì đọc lại follower và tính tăng trưởng. Sau cooldown của API, bot đọc lại một lần nữa để chốt số thực tế (follow thường trả dần trong cooldown nên số đọc ngay có thể chưa đủ).
- **Treo**: lặp buff liên tục, mỗi vòng chờ cooldown theo `next_at` mà API trả (thường ~15 phút/mục) cho tới khi bấm **⛔ dừng** (hoặc `/dung <mã đơn>`). Sau mỗi vòng buff xong, đơn treo hiện tại được chốt `done` và tự sinh đơn treo mới cùng account với số thứ tự = đơn lớn nhất + 1; nhiều account treo có thể chạy song song liên tục trên các worker (`worker_threads`) và các Chrome solver (`solver_pool`).

**Báo cáo từng đơn/account — ngay lập tức, không chờ các đơn sau:** mỗi đơn chỉ có đúng một @username/link. Buff xong một vòng của đơn, bot nhắn ngay cho chủ đơn một tin riêng gồm: account/link, số vòng, API vòng này (TF/FM), follow **trước → sau** của vòng đó; xong đơn thì đơn kế tiếp đủ điều kiện sẽ được nhận (các đơn khác account có thể chạy song song ở worker khác). Ở chế độ treo, đơn buff xong vòng này sẽ chốt `done` rồi tự sinh đơn treo mới (mã kế tiếp) cho đúng account đó; đơn mới vào hàng đợi chờ cooldown, hết hạn thì buff vòng tiếp theo và báo cáo tiếp. Sau cooldown, khi đọc chốt mà số follow thực khác số đọc ngay, bot gửi thêm một tin **🔒 Chốt** của đơn cũ.

**Quản lí theo account (`accounts.json`):** bot tự ghi file `accounts.json` cạnh `orders.json`, tổng hợp theo từng `@username` trên tất cả đơn: tổng API đã báo, tổng follow thực, số vòng đã chạy/OK, trước→sau gần nhất, các mã đơn đã gắn. Muốn xem nhanh người dùng nào được buff bao nhiêu thì mở file này, không cần lục từng đơn. Cả hai file đều tự tạo lần đầu chạy.

**Terminal PC dùng Rich Live (cập nhật tại chỗ, không nháy):** bảng TikTok Bot được vẽ bằng `rich.live.Live` với `refresh_per_second=2`, `screen=True`, tự vẽ lại tại chỗ bằng `rich.table.Table`; phía trên bảng là dòng tổng (đang chạy/chờ, API tổng, Follow thực tổng) trong cùng `Live` (`rich.console.Group`). Dữ liệu và hiển thị tách riêng: các luồng bot chỉ ghi sự kiện vào bộ đệm chung và engine ghi số liệu vào `orders.json`; một luồng sampler riêng cập nhật snapshot dưới `threading.Lock()`, không luồng nào tự vẽ bảng sau mỗi kết quả account. Bảng gồm các cột **STT / Tài khoản**, **Chế độ**, **Đang buff**, **API**, **Follow thực**, **Acc / API**, **Trạng thái**: dòng đang buff tô xanh (`bold green on #134e1a`), dòng đang chờ làm mờ (`dim`), cột số `API`/`Follow thực` căn phải, các cột chữ căn trái và tự cắt gọn bằng dấu `…` khi cửa sổ hẹp. Cột **Acc / API** hiển thị đếm ngược của account đang xử lý (theo API sớm nhất) và thời gian còn lại riêng của từng API (TF/FM), hoặc `hẹn chạy ...` khi đơn đang chờ lịch hẹn dài hơn cooldown API; đơn đang xếp hàng có thêm `⏱ ~...` là thời gian dự kiến chờ. Cài gói cần thiết: `pip install rich`. Bấm `Ctrl+C` để dừng như cũ; khi thoát, bot bật `STOP`, đóng toàn bộ Chrome trong pool, Rich Live thoát màn hình tại chỗ và trả lại terminal bình thường.

Trạng thái:

- **🎯 Quota ngày + quỹ quota thưởng (admin/ref)**: mỗi user mặc định **10 lượt/ngày** (reset 0h giờ Việt Nam). **Quota tính theo từng acc được buff**: tạo đơn không trừ lượt — mỗi acc/vòng buff xong thành công (kể cả vòng treo do tool tự sinh) trừ 1 lượt; vòng lỗi/chờ cooldown/bị chặn không trừ, lượt giữ chỗ được hoàn về đúng nguồn (ngày hoặc quỹ thưởng). Hết lượt hôm nay: đơn treo bị **ngắt hẳn chuỗi** (`⛔ Hết quota hôm nay — đã ngắt treo`, không tự sinh vòng kế tiếp — muốn chạy lại phải tạo đơn treo mới hôm sau), riêng đơn buff trực tiếp đang chờ thì để tới 0h hôm sau chạy tiếp và trừ lượt của ngày mới (đơn đang chạy dở khi hết lượt vẫn trừ cho acc đó). Treo 10 acc cùng lúc thì buff xong acc nào trừ quota acc đó. Admin không bị giới hạn. **Quỹ quota thưởng cộng dồn**: `/tangquota <id hoặc @username> [số]` cộng thẳng vào quỹ thưởng; **không reset theo ngày, không kẹp trần 15/15** — lúc tiêu hao, lượt ngày được dùng trước, hết lượt ngày mới trừ dần quỹ thưởng. Nút admin **📉 giảm quota**: bấm rồi gửi `<telegram_id hoặc @telegram_username> [số lượt]` (hoặc `/giamquota <id> [số]`) để giảm: trừ quỹ thưởng trước, còn thiếu mới trừ lượt hôm nay. Nút admin **🚫 chặn** / **🗑 xóa đơn**: bấm rồi gửi `@username` / mã đơn hoặc `@username` TikTok tương ứng (tương đương `/chan @username`, `/xoadon <mã>`, `/xoadonuser @username` — xóa mọi đơn khớp username đó, trừ đơn đang chạy). Bấm **🎁 giới thiệu** hoặc gõ `/ref` để lấy link `https://t.me/<bot>?start=ref_<id>` và xem quota còn lại. Người mới nhắn `/start ref_<id>` lần đầu được tính 1 lượt ref: **cả người giới thiệu và người được giới thiệu đều được +5 lượt thưởng cộng dồn** (không reset, không giới hạn trần); mỗi người chỉ được tính là người được giới thiệu 1 lần, không tự giới thiệu mình, người đã dùng bot trước đó không tính là người mới. Cấu hình: `daily_order_limit` (mặc định 10), `referral_bonus_orders` (mặc định 5); `referral_bonus_mode` mặc định `"persistent"`, giá trị `"daily"`/`"once"` của config cũ vẫn được chấp nhận nhưng đều xử lý thành quỹ thưởng cộng dồn.
- **📊 trạng thái đơn** (khách): chỉ thấy đơn của chính mình — thanh tiến độ, số API báo theo từng nguồn (TF/FM), follow thực đo trực tiếp từ TikTok, lỗi nếu có, kèm **đồng hồ chờ riêng của từng account** (`⏳ Acc: còn ...`) và **riêng từng API** (`⏱ API: TF còn ..., FM còn ...`).
- **🛠 trạng thái admin**: mọi user — đơn đang buff, đơn/account đang chờ trong hàng đợi (kèm đồng hồ chờ riêng từng acc và từng API, cùng `⏱ Dự kiến chờ` cho từng đơn xếp hàng), tổng API và tổng follow thực tất cả user, kèm top 5 account tăng follow nhiều nhất. Admin dừng đơn người khác bằng `/dung <mã đơn>`, xóa đơn bất kỳ bằng `/xoadon <mã đơn>`. Trạng thái đơn của khách cũng hiện `⏱ Dự kiến chờ` cho đơn đang xếp hàng, và tin xác nhận tạo đơn hiện dự kiến chờ cho từng đơn vừa tạo.
- **Chặn username (chỉ admin)**: `/chan @username` chặn một username — từ lúc đó mọi người gửi username đó vào nháp hoặc tạo đơn đều bị từ chối, đơn đã tạo từ trước cũng không được buff nữa. `/bochan @username` gỡ chặn, `/dschan` xem danh sách đang chặn. Danh sách chặn lưu bền trong `orders.json` (khóa `blocked`), khởi động lại bot vẫn còn.
- **☕ lý cà phê**: bot gửi ảnh `donate_qr.jpg` kèm caption: *“bạn có thể donate cho tôi ly cà phê với qr trên,đây là nguồn tài nguyên dồi dào để tôi chạy bot cho ae”*.

Dừng bot: `Ctrl+C` ở cửa sổ bot. Bot bật cờ `STOP` để các vòng chờ solver/CDP thoát nhanh, đóng toàn bộ Chrome/Xvfb trong `ChromeSolverPool` (không để tiến trình mồ côi) rồi mới thoát. Đơn đang chạy dở sẽ được đưa về hàng đợi và tiếp tục khi mở bot lại (vòng buff bị ngắt giữa chừng sẽ được ghi là `interrupted`); cooldown của API vẫn được giữ trong `orders.json`.

## 4. Dùng CLI trực tiếp (không qua Telegram)

```
py tiktok_auto_boost.py --solver chromium -p all -s auto -u @username -w 1 --solver-pool 1
py tiktok_auto_boost.py --solver chromium -p tikfollowers -s 1 -u @username,@username2 --workers 2 --solver-pool 2
py tiktok_auto_boost.py --help
```

- `-p`: `all` | `tikfollowers` | `tikfames`
- `-s`: `auto` (mặc định) | `1` followers | `2` likes | `3` views | `4` shares | `5` all
- `--solver`: `auto` | `chromium` | `chrome` | `capsolver` | `2captcha` | `none`
- `--workers` (`-w`): số luồng xử lý account song song (mặc định 2); `--solver-pool`: số tiến trình Chrome giải Turnstile song song khi dùng `--solver chromium` (1–4, mặc định theo `--workers`); muốn buff N account cùng lúc thì đặt cả `--workers` và `--solver-pool` ≥ N (tối đa 4 Chrome).

State của CLI nằm ở `tik_state.json` (lượt đã báo/cooldown theo nguồn) và `tik_followers.json`; báo cáo CSV xuất ra `report_<thời gian>.csv` khi dừng. Bot lưu đơn + cooldown API trong `orders.json` và sổ tổng hợp theo account trong `accounts.json`. Các file này tự tạo lần đầu chạy, không cần kèm theo trong ZIP.

## 5. Ghi chú vận hành

- PC phải mở máy và có mạng trong lúc bot chạy; tắt máy/đóng cửa sổ `run_bot.bat` là bot dừng (đơn treo sẽ chạy tiếp khi mở lại).
- Mỗi account bị API khóa cooldown riêng (thường ~15 phút) — đây là giới hạn của phía provider. Bot **không gửi vượt cooldown** và cũng không đứng chờ giữ luồng: đơn đang chờ được xếp lại hàng đợi, các đơn khác đủ điều kiện chạy trước, tới mốc hết chờ đơn đó quay lại theo thứ tự số đơn. Thời gian chờ được tính riêng cho từng account và từng API (TF/FM), hiển thị trong trạng thái đơn, trạng thái admin và bảng terminal.
- `worker_threads` (mặc định 2, `config.example.json` gợi ý 4): tăng lên 3–4 khi có nhiều account khác nhau cần buff song song; đơn cùng một account vẫn tự xếp hàng chờ nhau. Đặt 1 nếu muốn chạy tuần tự như cũ. Các request của cùng một provider giờ chạy song song thật (không còn khóa tuần tự), nên số request đồng thời bị giới hạn bởi `worker_threads` và số lần giải Turnstile đồng thời bị giới hạn bởi `solver_pool` (hoặc solver API).
- `solver_pool` (mặc định 2, từ 1 đến 4, env `BOT_SOLVER_POOL`): số tiến trình Chrome độc lập trong `ChromeSolverPool` để giải Turnstile song song; tăng lên 3–4 nếu thường xuyên có nhiều account/TF-FM cùng gặp thử thách Turnstile. Muốn buff N account cùng lúc thì đặt `worker_threads` ≥ N và `solver_pool` ≥ N (tối đa 4 Chrome). Mỗi Chrome tốn thêm RAM/CPU nên không nên đặt cao hơn mức cần thiết; trên máy yếu để 1–2. Với solver `chrome` (Chrome CDP đã bật sẵn) chỉ có một Chrome nên bước giải Turnstile vẫn lần lượt; muốn giải song song hãy dùng `solver: "chromium"` + `solver_pool` hoặc solver API.
- Solver `auto` trên Windows: nếu đã cài `CAPSOLVER_API_KEY`/`TWOCAPTCHA_API_KEY` thì dùng solver trả phí đó; ngược lại dùng Chrome cục bộ. Muốn ép dùng Chrome cục bộ: đặt `"solver": "chromium"` trong `config.json`.
- Đừng mở hai bản bot cùng một token song song (Telegram chỉ cho một nơi nhận update long polling tại một thời điểm).

## 6. File trong ZIP

`tiktok_auto_boost.py`, `order_engine.py`, `telegram_bot.py`, `requirements.txt`, `config.example.json`, `donate_qr.jpg`, `install.bat`, `run_bot.bat`, `run_cli.bat`, `README.md`.
