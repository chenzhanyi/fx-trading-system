//+------------------------------------------------------------------+
//| FxOrderEA.mq4 —— 下單 EA（橋接協議 v2；實盤並軌 P3）                    |
//|                                                                  |
//| 與只讀 EA（FxBridgeEA）分開：只讀 EA 照舊供行情；本 EA 只跑在指定的模擬交易帳戶。 |
//| 協議：docs/橋接協議.md 的 v2 一節。傳輸：MT4 WebRequest（只能往外連 ⟹ 輪詢）。  |
//| 安裝：mt4/下單EA安裝說明.md。Python 對應實現：src/fx/live/sim_broker.py 的 SimOrderEA。 |
//|                                                                  |
//| 規則：                                                            |
//| - 帳戶守衛：IsDemo() 且 AccountNumber()、AccountServer() 與輸入參數一致，否則不取指令。 |
//| - 每條指令帶 cid：已處理過的 cid 直接回報上次結果（清單持久化在 MQL4/Files）；     |
//|   開倉／掛單前再掃一遍訂單與歷史的註釋，已有此 cid 就不再下。                    |
//| - 過了 not_after（EA 時鐘 TimeGMT()）的指令不執行，回報 expired。               |
//| - 只對重報價、伺服器忙、價格變動、交易環境忙重試（RefreshRates 後用新價），        |
//|   從不擅自改價、改量、改止損；券商錯誤碼原樣回報。                             |
//| - 開倉／掛單在含糊錯誤後重試前，先重掃訂單與歷史的註釋：已有此 cid ⟹ 當成功，不再下。|
//| - 2.02：重試迴圈每次送出前再查 not_after，過期即回報 expired（不在過期後成交）。          |
//| - 2.06：InpGuard 預設 host；InpToken 空著 ⟹ 讀 MQL4/Files/FxOrderEA.token（工作站執行器放的），不必載入參數檔。|
//| - 2.05：令牌去掉前後空白；令牌為空就不帶令牌標頭（接收端回 401，一看就知道），啟動時提示令牌是否已填。|
//| - 2.04：InpGuard="host"（按電腦走）：守衛不看帳號與真假倉，跟隨終端當下登入的帳戶，        |
//|   帳戶類型照實回報，真倉能否下單由工作站網關決定；指令帶 acct 時須等於當下帳號，      |
//|   否則拒絕（帳戶已切換）。同一路徑的連線錯誤每 60 秒最多記一次。                    |
//| - 2.01：品種回報 lot_size／tick_size／tick_value；已平倉記錄回報 profit／swap／   |
//|   commission（網關按券商實際盈虧算熔斷與回撤；核對合約大小）。                    |
//+------------------------------------------------------------------+
#property copyright "外匯交易系統"
#property version   "2.06"
#property strict
#property description "下單 EA（橋接協議 v2）：只在指定模擬帳戶上執行網關指令。"

#define EA_VERSION   "2.06"
#define MAX_SYMS     32
#define MAX_DONE     500
#define MAX_RESULTS  50

input string InpUrl        = "http://127.0.0.1";   // 網關地址（經 Windows 本機轉接；不帶路徑，結尾不要斜線）
input string InpToken      = "";                   // 共享令牌（與接收端相同）
input string InpGuard      = "host";               // account = 只許下面的模擬帳號；host = 按電腦走，跟隨當下登入的帳戶
input int    InpLogin      = 0;                    // account 模式：只許這個帳號（0 = 一律不交易）
input string InpServer     = "FXCM-USDDemo02";     // 只許這個服務器
input string InpSymbols    = "EURUSD,XAUUSD";      // 管理的品種（券商品種名）
input int    InpSlippage   = 3;                    // 市價單允許滑點（point）
input int    InpMaxRetries = 3;                    // 只對 138/4/135/136/146 重試的次數
input int    InpBookSec    = 5;                    // 定時推持倉快照間隔（秒）
input int    InpTimeoutMs  = 5000;                 // 每次請求的超時（毫秒）
input bool   InpVerbose    = false;                // 詳細日誌

string   g_url = "";
string   g_boot = "";
string   g_sym[];
int      g_n = 0;
datetime g_lastBook = 0;
string   g_needBook = "init";
// 已處理的 cid（環形，持久化）
string   g_doneCid[];
string   g_doneStatus[];
int      g_doneErr[];
int      g_doneTicket[];
int      g_doneN = 0;
// 未被網關 acked 的結果（JSON 片段）
string   g_resCid[];
string   g_resJson[];
int      g_resN = 0;
datetime g_backoffUntil = 0;
string   g_errPath = "";
string   g_token = "";
string   g_tokenFrom = "";
datetime g_errAt = 0;
int      g_backoff = 1;

//+------------------------------------------------------------------+
int OnInit()
  {
   if(IsTesting())
     {
      Print("FxOrderEA：策略測試器裡不能用 WebRequest。");
      return(INIT_FAILED);
     }
   g_url = InpUrl;
   if(StringFind(g_url, "http://") != 0 && StringFind(g_url, "https://") != 0)
     {
      Print("FxOrderEA：InpUrl 必須以 http:// 或 https:// 開頭");
      return(INIT_PARAMETERS_INCORRECT);
     }
   string parts[];
   int k = StringSplit(InpSymbols, ',', parts);
   ArrayResize(g_sym, 0);
   g_n = 0;
   for(int i = 0; i < k && g_n < MAX_SYMS; i++)
     {
      string s = parts[i];
      StringTrimLeft(s);
      StringTrimRight(s);
      if(s == "") continue;
      SymbolSelect(s, true);
      ArrayResize(g_sym, g_n + 1);
      g_sym[g_n] = s;
      g_n++;
     }
   MathSrand((int)GetTickCount() ^ (int)TimeLocal());
   g_boot = "";
   string hex = "0123456789abcdef";
   for(int j = 0; j < 16; j++)
      g_boot += StringSubstr(hex, MathRand() % 16, 1);
   ArrayResize(g_doneCid, MAX_DONE);
   ArrayResize(g_doneStatus, MAX_DONE);
   ArrayResize(g_doneErr, MAX_DONE);
   ArrayResize(g_doneTicket, MAX_DONE);
   ArrayResize(g_resCid, MAX_RESULTS);
   ArrayResize(g_resJson, MAX_RESULTS);
   LoadDone();
   LoadToken();
   EventSetTimer(1);
   Print("FxOrderEA ", EA_VERSION, " 已啟動：", g_n, " 個品種 → ", g_url, "；守衛 ",
         (GuardOk() ? "通過" : "未通過（不會取指令）"), "；已處理 cid ", g_doneN, " 條；模式 ", InpGuard,
         (g_token == "" ? "；⚠ 令牌未填（參數與 MQL4/Files/FxOrderEA.token 都沒有）" : "；令牌已填（" + g_tokenFrom + "）"));
   return(INIT_SUCCEEDED);
  }

void OnDeinit(const int reason)
  {
   EventKillTimer();
  }

void OnTick() {}

//+------------------------------------------------------------------+
void LoadToken()
  {
   g_token = StringTrimLeft(StringTrimRight(InpToken));     // MQL4：回傳去掉空白後的新字串
   g_tokenFrom = "輸入參數";
   if(g_token != "") return;
   int h = FileOpen("FxOrderEA.token", FILE_READ | FILE_TXT | FILE_ANSI);
   if(h == INVALID_HANDLE) { g_tokenFrom = ""; return; }
   if(!FileIsEnding(h)) g_token = StringTrimLeft(StringTrimRight(FileReadString(h)));
   FileClose(h);
   g_tokenFrom = (g_token != "" ? "令牌檔" : "");
  }

bool GuardOk()
  {
   if(InpGuard == "host") return(AccountNumber() > 0 && IsConnected());
   return(IsDemo() && InpLogin > 0 && AccountNumber() == InpLogin && AccountServer() == InpServer);
  }

//--- 持久化：MQL4/Files/FxOrderEA_done_<帳號>.csv，每行 cid,status,err,ticket,.（結尾的「.」= 整行寫完；2.02 以前的舊行沒有，照收）
string DoneFile()
  {
   return("FxOrderEA_done_" + IntegerToString(InpGuard == "host" ? AccountNumber() : InpLogin) + ".csv");
  }

void RememberDone(const string cid, const string status, int err, int ticket)
  {
   int slot = g_doneN % MAX_DONE;
   g_doneCid[slot] = cid;
   g_doneStatus[slot] = status;
   g_doneErr[slot] = err;
   g_doneTicket[slot] = ticket;
   g_doneN++;
  }

void LoadDone()
  {
   g_doneN = 0;
   int h = FileOpen(DoneFile(), FILE_READ | FILE_TXT | FILE_ANSI);
   if(h == INVALID_HANDLE) return;
   while(!FileIsEnding(h))
     {
      string line = FileReadString(h);
      string f[];
      int nf = StringSplit(line, ',', f);
      if((nf == 5 && f[4] == ".") || nf == 4)        // 5 欄缺結尾「.」= 寫到一半斷電，丟掉（免得把截斷的票號當真）
         if(StringLen(f[0]) == 16 && f[1] != "" && f[3] != "")
            RememberDone(f[0], f[1], (int)StringToInteger(f[2]), (int)StringToInteger(f[3]));
     }
   FileClose(h);
  }

bool SaveDone(const string cid, const string status, int err, int ticket)
  {
   int h = FileOpen(DoneFile(), FILE_READ | FILE_WRITE | FILE_TXT | FILE_ANSI);
   if(h == INVALID_HANDLE)
     {
      Print("FxOrderEA：寫不進 ", DoneFile(), "，錯誤 ", GetLastError());
      return(false);
     }
   FileSeek(h, 0, SEEK_END);
   FileWriteString(h, cid + "," + status + "," + IntegerToString(err) + "," + IntegerToString(ticket) + ",.\r\n");
   FileFlush(h);
   FileClose(h);
   return(true);
  }

int FindDone(const string cid)
  {
   int n = (int)MathMin(g_doneN, MAX_DONE);
   for(int i = 0; i < n; i++)
      if(g_doneCid[i] == cid) return(i);
   return(-1);
  }

//--- JSON
string JS(const string s)
  {
   string out = "";
   int n = StringLen(s);
   for(int i = 0; i < n; i++)
     {
      ushort c = StringGetCharacter(s, i);
      if(c == '"') out += "\\\"";
      else if(c == '\\') out += "\\\\";
      else if(c < 32) out += " ";
      else out += ShortToString(c);
     }
   return("\"" + out + "\"");
  }

string B(bool v) { return(v ? "true" : "false"); }

string D(double v, int digits) { return(DoubleToString(v, digits)); }

string Envelope()
  {
   string s = "\"proto\":2,\"ea\":" + JS(EA_VERSION);
   s += ",\"source\":{\"server\":" + JS(AccountServer()) + ",\"company\":" + JS(AccountCompany()) + "}";
   s += ",\"times\":{\"server\":" + IntegerToString((long)TimeCurrent()) + ",\"gmt\":" + IntegerToString((long)TimeGMT())
        + ",\"local\":" + IntegerToString((long)TimeLocal()) + "}";
   s += ",\"account\":{\"login\":" + IntegerToString(AccountNumber()) + ",\"trade_mode\":" + JS(IsDemo() ? "demo" : "real")
        + ",\"currency\":" + JS(AccountCurrency()) + "}";
   s += ",\"boot\":" + JS(g_boot);
   return(s);
  }

string OrderJson(bool closed)
  {
   int dg = (int)MarketInfo(OrderSymbol(), MODE_DIGITS);
   if(dg <= 0) dg = 5;
   string s = "{\"ticket\":" + IntegerToString(OrderTicket()) + ",\"sym\":" + JS(OrderSymbol())
              + ",\"type\":" + IntegerToString(OrderType()) + ",\"lots\":" + D(OrderLots(), 2)
              + ",\"open_price\":" + D(OrderOpenPrice(), dg);
   if(closed)
      s += ",\"close_price\":" + D(OrderClosePrice(), dg) + ",\"close_time\":" + IntegerToString((long)OrderCloseTime())
           + ",\"profit\":" + D(OrderProfit(), 2) + ",\"swap\":" + D(OrderSwap(), 2)
           + ",\"commission\":" + D(OrderCommission(), 2);
   else
      s += ",\"sl\":" + D(OrderStopLoss(), dg) + ",\"tp\":" + D(OrderTakeProfit(), dg);
   s += ",\"magic\":" + IntegerToString(OrderMagicNumber()) + ",\"comment\":" + JS(OrderComment());
   if(!closed)
      s += ",\"open_time\":" + IntegerToString((long)OrderOpenTime());
   return(s + "}");
  }

string BuildBook(const string reason)
  {
   string s = "{" + Envelope() + ",\"reason\":" + JS(reason);
   s += ",\"terminal\":{\"connected\":" + B(IsConnected()) + ",\"trade_allowed\":" + B(IsTradeAllowed())
        + ",\"guard_ok\":" + B(GuardOk()) + "}";
   s += ",\"funds\":{\"balance\":" + D(AccountBalance(), 2) + ",\"equity\":" + D(AccountEquity(), 2)
        + ",\"margin\":" + D(AccountMargin(), 2) + ",\"free_margin\":" + D(AccountFreeMargin(), 2)
        + ",\"leverage\":" + IntegerToString(AccountLeverage()) + "}";
   s += ",\"symbols\":[";
   for(int i = 0; i < g_n; i++)
     {
      string sym = g_sym[i];
      int dg = (int)MarketInfo(sym, MODE_DIGITS);
      if(i > 0) s += ",";
      s += "{\"sym\":" + JS(sym) + ",\"digits\":" + IntegerToString(dg) + ",\"point\":" + D(MarketInfo(sym, MODE_POINT), dg)
           + ",\"bid\":" + D(MarketInfo(sym, MODE_BID), dg) + ",\"ask\":" + D(MarketInfo(sym, MODE_ASK), dg)
           + ",\"stop_level\":" + IntegerToString((int)MarketInfo(sym, MODE_STOPLEVEL))
           + ",\"freeze_level\":" + IntegerToString((int)MarketInfo(sym, MODE_FREEZELEVEL))
           + ",\"lot_step\":" + D(MarketInfo(sym, MODE_LOTSTEP), 8) + ",\"lot_min\":" + D(MarketInfo(sym, MODE_MINLOT), 8)
           + ",\"lot_max\":" + D(MarketInfo(sym, MODE_MAXLOT), 8)
           + ",\"trade_allowed\":" + B(MarketInfo(sym, MODE_TRADEALLOWED) != 0)
           + ",\"lot_size\":" + D(MarketInfo(sym, MODE_LOTSIZE), 2) + ",\"tick_size\":" + D(MarketInfo(sym, MODE_TICKSIZE), dg)
           + ",\"tick_value\":" + D(MarketInfo(sym, MODE_TICKVALUE), 8) + "}";
     }
   s += "],\"orders\":[";
   int n = 0;
   for(int i = 0; i < OrdersTotal() && n < 500; i++)
     {
      if(!OrderSelect(i, SELECT_BY_POS, MODE_TRADES)) continue;
      if(n > 0) s += ",";
      s += OrderJson(false);
      n++;
     }
   s += "],\"closed\":[";
   n = 0;
   for(int i = OrdersHistoryTotal() - 1; i >= 0 && n < 200; i--)
     {
      if(!OrderSelect(i, SELECT_BY_POS, MODE_HISTORY)) continue;
      if(OrderMagicNumber() == 0 || OrderType() > 5) continue;
      if(n > 0) s += ",";
      s += OrderJson(true);
      n++;
     }
   s += "],\"done\":[";
   int m = (int)MathMin(g_doneN, MAX_DONE);
   for(int i = 0; i < m; i++)
     {
      if(i > 0) s += ",";
      s += "{\"cid\":" + JS(g_doneCid[i]) + ",\"status\":" + JS(g_doneStatus[i]) + ",\"err\":" + IntegerToString(g_doneErr[i])
           + ",\"ticket\":" + IntegerToString(g_doneTicket[i]) + "}";
     }
   return(s + "]}");
  }

//--- HTTP
int Post(const string path, const string body, string &resp)
  {
   char data[], result[];
   string rheaders;
   int n = StringToCharArray(body, data, 0, WHOLE_ARRAY, CP_UTF8);
   if(n > 0) ArrayResize(data, n - 1);
   string tok = g_token;
   string headers = "Content-Type: application/json\r\n";
   if(tok != "") headers += "X-FX-Bridge-Token: " + tok + "\r\n";
   ResetLastError();
   int code = WebRequest("POST", g_url + path, headers, InpTimeoutMs, data, result, rheaders);
   resp = CharArrayToString(result, 0, WHOLE_ARRAY, CP_UTF8);
   bool say = (code == 200) || path != g_errPath || TimeLocal() - g_errAt >= 60;
   if(code != 200 && say) { g_errPath = path; g_errAt = TimeLocal(); }
   if(code == -1 && say)
      Print("FxOrderEA：連不上網關 ", g_url, path, "（錯誤 ", GetLastError(), "；4060 = WebRequest 白名單沒加）");
   else if(code != 200 && say)
      Print("FxOrderEA：", path, " 回應 HTTP ", code, "：", StringSubstr(resp, 0, 200));
   return(code);
  }

bool SendBook(const string reason)
  {
   string resp;
   int code = Post("/bridge/v2/book", BuildBook(reason), resp);
   if(code == 200)
     {
      g_lastBook = TimeLocal();
      g_needBook = "";
      return(true);
     }
   g_needBook = "reconnect";
   return(false);
  }

//--- 解析（回應是網關的緊湊 JSON；字段裡沒有嵌套對象，字符串不含引號與括號）
string JGet(const string obj, const string key)
  {
   int p = StringFind(obj, key);
   if(p < 0) return("");
   p += StringLen(key);
   if(StringGetCharacter(obj, p) == '"')
     {
      int q = StringFind(obj, "\"", p + 1);
      return(StringSubstr(obj, p + 1, q - p - 1));
     }
   int e = p;
   int n = StringLen(obj);
   while(e < n)
     {
      ushort c = StringGetCharacter(obj, e);
      if(c == ',' || c == '}') break;
      e++;
     }
   return(StringSubstr(obj, p, e - p));
  }

void FlushResults()
  {
   if(g_resN == 0) return;
   string body = "{" + Envelope() + ",\"results\":[";
   for(int i = 0; i < g_resN; i++)
     {
      if(i > 0) body += ",";
      body += g_resJson[i];
     }
   body += "]}";
   string resp;
   if(Post("/bridge/v2/results", body, resp) != 200) return;
   int p = StringFind(resp, "\"acked\":[");
   if(p < 0) return;
   int q = StringFind(resp, "]", p);
   string acked = StringSubstr(resp, p, q - p);
   int keep = 0;
   for(int i = 0; i < g_resN; i++)
     {
      if(StringFind(acked, "\"" + g_resCid[i] + "\"") >= 0) continue;
      g_resCid[keep] = g_resCid[i];
      g_resJson[keep] = g_resJson[i];
      keep++;
     }
   g_resN = keep;
  }

void QueueResult(const string cid, const string op, const string status, int err, const string msg, int ticket,
                 int rest, double price, double lots)
  {
   string j = "{\"cid\":" + JS(cid) + ",\"op\":" + JS(op) + ",\"status\":" + JS(status) + ",\"err\":" + IntegerToString(err)
              + ",\"msg\":" + JS(msg) + ",\"ticket\":" + IntegerToString(ticket) + ",\"rest_ticket\":" + IntegerToString(rest)
              + ",\"price\":" + D(price, 5) + ",\"lots\":" + D(lots, 2) + ",\"at\":" + IntegerToString((long)TimeCurrent()) + "}";
   if(g_resN >= MAX_RESULTS)
     {
      Print("FxOrderEA：未回報結果超過 ", MAX_RESULTS, " 條，丟最舊的（網關會由快照的 done 清單補記）");
      for(int i = 1; i < g_resN; i++) { g_resCid[i - 1] = g_resCid[i]; g_resJson[i - 1] = g_resJson[i]; }
      g_resN--;
     }
   g_resCid[g_resN] = cid;
   g_resJson[g_resN] = j;
   g_resN++;
  }

void Finish(const string cid, const string op, const string status, int err, const string msg, int ticket, int rest,
            double price, double lots)
  {
   RememberDone(cid, status, err, ticket);
   SaveDone(cid, status, err, ticket);
   QueueResult(cid, op, status, err, msg, ticket, rest, price, lots);
   Print("FxOrderEA：", op, " ", cid, " → ", status, (err != 0 ? " 錯誤 " + IntegerToString(err) : ""),
         (ticket > 0 ? " #" + IntegerToString(ticket) : ""), (msg != "" ? "（" + msg + "）" : ""));
  }

bool RetryCode(int err)
  {
   return(err == 4 || err == 135 || err == 136 || err == 138 || err == 146);
  }

bool LotsOk(const string sym, double lots)
  {
   double step = MarketInfo(sym, MODE_LOTSTEP), mn = MarketInfo(sym, MODE_MINLOT), mx = MarketInfo(sym, MODE_MAXLOT);
   if(step <= 0) return(false);
   double k = lots / step;
   return(lots >= mn - 1e-9 && lots <= mx + 1e-9 && MathAbs(k - MathRound(k)) < 1e-6);
  }

int FindByComment(const string cid)
  {
   for(int i = 0; i < OrdersTotal(); i++)
      if(OrderSelect(i, SELECT_BY_POS, MODE_TRADES) && StringFind(OrderComment(), cid) >= 0) return(OrderTicket());
   for(int i = OrdersHistoryTotal() - 1; i >= 0; i--)
      if(OrderSelect(i, SELECT_BY_POS, MODE_HISTORY) && StringFind(OrderComment(), cid) >= 0) return(OrderTicket());
   return(0);
  }

int FindRest(int ticket)
  {
   string tag = "from #" + IntegerToString(ticket);
   for(int i = 0; i < OrdersTotal(); i++)
      if(OrderSelect(i, SELECT_BY_POS, MODE_TRADES) && OrderComment() == tag) return(OrderTicket());
   return(0);
  }

void Execute(const string c)
  {
   string cid = JGet(c, "\"cid\":");
   string op = JGet(c, "\"op\":");
   string sym = JGet(c, "\"sym\":");
   int type = (int)StringToInteger(JGet(c, "\"type\":"));
   double lots = StringToDouble(JGet(c, "\"lots\":"));
   double price = StringToDouble(JGet(c, "\"price\":"));
   double sl = StringToDouble(JGet(c, "\"sl\":"));
   double tp = StringToDouble(JGet(c, "\"tp\":"));
   int magic = (int)StringToInteger(JGet(c, "\"magic\":"));
   string comment = JGet(c, "\"comment\":");
   int ticket = (int)StringToInteger(JGet(c, "\"ticket\":"));
   long notAfter = StringToInteger(JGet(c, "\"not_after\":"));
   if(StringLen(cid) != 16) { Print("FxOrderEA：指令缺 cid，忽略：", StringSubstr(c, 0, 120)); return; }

   int d = FindDone(cid);
   if(d >= 0)
     {
      QueueResult(cid, op, g_doneStatus[d], g_doneErr[d], "重複的指令：回報上次結果", g_doneTicket[d], 0, 0, 0);
      return;
     }
   if((long)TimeGMT() > notAfter) { Finish(cid, op, "expired", -2, "已過 not_after，不執行", 0, 0, 0, 0); return; }
   if(!GuardOk()) { Finish(cid, op, "rejected", -1, "帳戶守衛未通過", 0, 0, 0, 0); return; }
   string acct = JGet(c, "\"acct\":");
   if(acct != "" && StringToInteger(acct) != AccountNumber()) { Finish(cid, op, "rejected", -8, "帳戶已切換（指令給 " + acct + "）", 0, 0, 0, 0); return; }
   if(MarketInfo(sym, MODE_DIGITS) <= 0) { Finish(cid, op, "rejected", -3, "品種不存在", 0, 0, 0, 0); return; }
   if(op == "open" || op == "pending")
     {
      int seen = FindByComment(cid);
      if(seen > 0 && OrderSelect(seen, SELECT_BY_TICKET))
        {
         Finish(cid, op, "done", 0, "訂單註釋已有此 cid", seen, 0, OrderOpenPrice(), OrderLots());
         return;
        }
      if(!LotsOk(sym, lots)) { Finish(cid, op, "rejected", -4, "手數不合券商步長或上下限（EA 不擅自改量）", 0, 0, 0, 0); return; }
     }
   int err = 0;
   for(int attempt = 0; attempt <= InpMaxRetries; attempt++)
     {
      if(attempt > 0 && (op == "open" || op == "pending"))
        {
         // 含糊錯誤（伺服器忙、超時）時單可能其實已下：重試前再掃一遍註釋，已有此 cid 就當成功，不下第二張
         int again = FindByComment(cid);
         if(again > 0 && OrderSelect(again, SELECT_BY_TICKET))
           {
            Finish(cid, op, "done", 0, "重試前發現訂單註釋已有此 cid", again, 0, OrderOpenPrice(), OrderLots());
            return;
           }
        }
      // 每次重試前都要再看一次期限：網關過了 not_after 會判「遺失」並以新 cid 重新規劃，
      // 舊指令若此時才成交就會重複持倉（2.02 修正；2.01 只在開頭查一次）
      if(attempt > 0 && (long)TimeGMT() > notAfter)
        {
         Finish(cid, op, "expired", -2, "重試期間已過 not_after，不再送出", 0, 0, 0, 0);
         return;
        }
      RefreshRates();
      ResetLastError();
      double bid = MarketInfo(sym, MODE_BID), ask = MarketInfo(sym, MODE_ASK);
      double modifyPrice = 0;
      if(op == "open")
        {
         int t = OrderSend(sym, type, lots, (type == OP_BUY ? ask : bid), InpSlippage, sl, tp, comment, magic, 0, clrNONE);
         if(t > 0 && OrderSelect(t, SELECT_BY_TICKET)) { Finish(cid, op, "done", 0, "", t, 0, OrderOpenPrice(), OrderLots()); return; }
        }
      else if(op == "pending")
        {
         int t = OrderSend(sym, type, lots, price, 0, sl, tp, comment, magic, 0, clrNONE);
         if(t > 0) { Finish(cid, op, "done", 0, "", t, 0, price, lots); return; }
        }
      else if(op == "modify")
        {
         if(!OrderSelect(ticket, SELECT_BY_TICKET) || OrderCloseTime() != 0) { Finish(cid, op, "rejected", -7, "票據不存在", 0, 0, 0, 0); return; }
         modifyPrice = (OrderType() > OP_SELL ? price : OrderOpenPrice());
         if(OrderModify(ticket, modifyPrice, sl, tp, 0, clrNONE)) { Finish(cid, op, "done", 0, "", ticket, 0, modifyPrice, 0); return; }
        }
      else if(op == "close")
        {
         if(!OrderSelect(ticket, SELECT_BY_TICKET) || OrderCloseTime() != 0) { Finish(cid, op, "rejected", -7, "票據不存在", 0, 0, 0, 0); return; }
         double cp = (OrderType() == OP_BUY ? bid : ask);
         if(OrderClose(ticket, lots, cp, InpSlippage, clrNONE)) { Finish(cid, op, "done", 0, "", ticket, FindRest(ticket), cp, lots); return; }
        }
      else if(op == "delete")
        {
         if(OrderDelete(ticket, clrNONE)) { Finish(cid, op, "done", 0, "", ticket, 0, 0, 0); return; }
        }
      else
        {
         Finish(cid, op, "rejected", -6, "未知 op", 0, 0, 0, 0);
         return;
        }
      err = GetLastError();
      if(op == "modify" && err == 1) { Finish(cid, op, "done", 0, "無變化", ticket, 0, modifyPrice, 0); return; }
      if(!RetryCode(err)) break;
      Sleep(300);
     }
   Finish(cid, op, "rejected", err, "券商錯誤 " + IntegerToString(err), 0, 0, 0, 0);
  }

//+------------------------------------------------------------------+
void OnTimer()
  {
   if(TimeLocal() < g_backoffUntil) return;
   if(g_needBook != "")
     {
      if(!SendBook(g_needBook))
        {
         g_backoffUntil = TimeLocal() + g_backoff;
         g_backoff = (int)MathMin(g_backoff * 2, 30);
         return;
        }
      g_backoff = 1;
     }
   FlushResults();
   bool acted = false;
   if(GuardOk() && IsTradeAllowed() && !IsTradeContextBusy())
     {
      string resp;
      string body = "{" + Envelope() + ",\"max\":1}";
      if(Post("/bridge/v2/commands", body, resp) == 200)
        {
         int p = StringFind(resp, "\"commands\":[");
         if(p >= 0)
           {
            int pos = p + 12;
            while(true)
              {
               int a = StringFind(resp, "{", pos);
               int e = StringFind(resp, "]", pos);
               if(a < 0 || (e >= 0 && e < a)) break;
               int b = StringFind(resp, "}", a);
               if(b < 0) break;
               Execute(StringSubstr(resp, a, b - a + 1));
               acted = true;
               pos = b + 1;
              }
           }
        }
     }
   if(acted)
     {
      FlushResults();
      SendBook("action");
     }
   else if(TimeLocal() - g_lastBook >= InpBookSec)
      SendBook(g_lastBook == 0 ? "init" : "periodic");
  }
//+------------------------------------------------------------------+
