//+------------------------------------------------------------------+
//| FxBridgeEA.mq4 —— 只讀 EA：把 M1 K 線和點差推給 Mac 上的接收端          |
//|                                                                  |
//| 只讀：本文件不含任何下單、改單、平倉、刪單的代碼（測試會掃描源碼保證這一點）。 |
//| 協議：docs/橋接協議.md（v1）。傳輸：MT4 內置 WebRequest，HTTP POST JSON。   |
//| 安裝：mt4/安裝說明.md。                                             |
//|                                                                  |
//| 首次連接時請按安裝說明的「第一次運行時檢查」核對行情與補發。                |
//+------------------------------------------------------------------+
#property copyright "外匯交易系統"
#property version   "1.02"
#property strict
#property description "只讀 EA：推送 M1 與點差到接收端。不下單、不讀賬號餘額持倉。"

#define EA_VERSION   "1.02"
#define MAX_SYMS     32

//--- 輸入參數
input string InpUrl          = "http://192.168.1.20:8790"; // 接收端地址（本機局域網 IP:端口，不帶路徑）
input string InpToken        = "";                         // 共享令牌（與接收端相同）
input string InpSourceInstance = "";                       // 可選發送端標識；備用終端可填 office-rf65f5l
input string InpSymbols      = "EURUSD,XAUUSD";            // 品種（券商品種名，逗號分隔，可帶後綴）
input int    InpBackfillDays = 7;                          // 回補上限（天，0–60）
input int    InpBatchBars    = 300;                        // 每包最多根數（≤ 接收端上限 1000）
input int    InpQueueMax     = 1440;                       // 每品種實時點差記錄隊列上限（溢出丟最舊）
input int    InpHeartbeatSec = 10;                         // 心跳間隔（秒）
input int    InpTimeoutMs    = 5000;                       // 每次請求的超時（毫秒）
input bool   InpVerbose      = false;                      // 詳細日誌

//--- 品種
string   g_sym[];
int      g_digits[];
double   g_point[];
bool     g_active[];      // 接收端接受了這個品種
datetime g_cursor[];      // 下一根要發的 K 線開盤時刻（服務器時間）；0 = 還沒定
int      g_n = 0;

//--- 當前正在形成的那一分鐘的點差採樣
datetime g_formT[];
int      g_sCnt[];
int      g_sMax[];
double   g_sSum[];
int      g_sLast[];

//--- 已收盤分鐘的點差記錄：每品種一個環形隊列，攤平成一維數組（品種 i 佔 [i*Q, (i+1)*Q)）
datetime g_qT[];
int      g_qC[];
int      g_qMx[];
double   g_qAvg[];
int      g_qN[];
long     g_qOff[];
int      g_qHead[];
int      g_qCnt[];
int      g_Q = 0;
long     g_dropped = 0;

//--- 連接
string   g_url = "";
bool     g_needHello = true;
datetime g_backoffUntil = 0;   // TimeLocal() 秒
int      g_backoff = 1;
datetime g_lastHb = 0;
datetime g_lastErrPrint = 0;
bool     g_online = false;

//+------------------------------------------------------------------+
int OnInit()
  {
   if(InpSourceInstance != "" && !ValidSourceInstance(InpSourceInstance))
     {
      Print("FxBridgeEA：來源實例須為 1–32 個安全 ASCII 字符，且以英數字開頭");
      return(INIT_PARAMETERS_INCORRECT);
     }
   if(IsTesting())
     {
      Print("FxBridgeEA：策略測試器裡不能用 WebRequest，這個 EA 只在實時圖表上運行。");
      return(INIT_FAILED);
     }
   g_url = InpUrl;
   while(StringLen(g_url) > 0 && StringSubstr(g_url, StringLen(g_url) - 1, 1) == "/")
      g_url = StringSubstr(g_url, 0, StringLen(g_url) - 1);
   if(StringFind(g_url, "http://") != 0 && StringFind(g_url, "https://") != 0)
     {
      Print("FxBridgeEA：接收端地址要以 http:// 開頭，例如 http://192.168.1.20:8790");
      return(INIT_PARAMETERS_INCORRECT);
     }
   if(InpBackfillDays < 0 || InpBackfillDays > 60 || InpBatchBars < 1 || InpBatchBars > 1000 ||
      InpQueueMax < 10 || InpHeartbeatSec < 2 || InpTimeoutMs < 500)
     {
      Print("FxBridgeEA：參數超出範圍（回補 0–60 天；每包 1–1000 根；隊列 ≥ 10；心跳 ≥ 2 秒；超時 ≥ 500 毫秒）");
      return(INIT_PARAMETERS_INCORRECT);
     }

   string parts[];
   ushort sep = StringGetCharacter(",", 0);
   int k = StringSplit(InpSymbols, sep, parts);
   // 修改輸入參數會重新 OnInit，但全域變數可能保留上一輪的值。
   g_n = 0;
   ArrayResize(g_sym, 0);
   for(int j = 0; j < k && g_n < MAX_SYMS; j++)
     {
      string s = StringTrimRight(StringTrimLeft(parts[j]));
      if(s == "")
         continue;
      if(!SymbolSelect(s, true))
        {
         Print("FxBridgeEA：券商沒有品種 ", s, "（或無法加入市場報價），跳過");
         continue;
        }
      ArrayResize(g_sym, g_n + 1);
      g_sym[g_n] = s;
      g_n++;
     }
   if(g_n == 0)
     {
      Print("FxBridgeEA：沒有可用的品種，請檢查參數 InpSymbols");
      return(INIT_PARAMETERS_INCORRECT);
     }
   ArrayResize(g_digits, g_n);
   ArrayResize(g_point, g_n);
   ArrayResize(g_active, g_n);
   ArrayResize(g_cursor, g_n);
   ArrayResize(g_formT, g_n);
   ArrayResize(g_sCnt, g_n);
   ArrayResize(g_sMax, g_n);
   ArrayResize(g_sSum, g_n);
   ArrayResize(g_sLast, g_n);
   ArrayResize(g_qHead, g_n);
   ArrayResize(g_qCnt, g_n);
   g_Q = InpQueueMax;
   ArrayResize(g_qT, g_n * g_Q);
   ArrayResize(g_qC, g_n * g_Q);
   ArrayResize(g_qMx, g_n * g_Q);
   ArrayResize(g_qAvg, g_n * g_Q);
   ArrayResize(g_qN, g_n * g_Q);
   ArrayResize(g_qOff, g_n * g_Q);
   for(int i = 0; i < g_n; i++)
     {
      g_digits[i] = (int)MarketInfo(g_sym[i], MODE_DIGITS);
      g_point[i]  = MarketInfo(g_sym[i], MODE_POINT);
      g_active[i] = false;
      g_cursor[i] = 0;
      g_formT[i]  = 0;
      ResetSamples(i);
      g_qHead[i] = 0;
      g_qCnt[i]  = 0;
     }
   g_needHello = true;
   g_backoffUntil = 0;
   g_backoff = 1;
   g_lastHb = 0;
   g_lastErrPrint = 0;
   g_online = false;
   g_dropped = 0;
   if(!EventSetTimer(1))
     {
      Print("FxBridgeEA：定時器設置失敗，錯誤 ", GetLastError());
      return(INIT_FAILED);
     }
   Print("FxBridgeEA ", EA_VERSION, " 已啟動（只讀，不下單）：", g_n, " 個品種 → ", g_url);
   return(INIT_SUCCEEDED);
  }

bool ValidSourceInstance(const string value)
  {
   int n = StringLen(value);
   if(n < 1 || n > 32)
      return(false);
   for(int i = 0; i < n; i++)
     {
      ushort ch = StringGetCharacter(value, i);
      bool alphaNum = (ch >= 'A' && ch <= 'Z') || (ch >= 'a' && ch <= 'z') || (ch >= '0' && ch <= '9');
      if(i == 0 && !alphaNum)
         return(false);
      if(!alphaNum && ch != '.' && ch != '_' && ch != '-')
         return(false);
     }
   return(true);
  }

//+------------------------------------------------------------------+
void OnDeinit(const int reason)
  {
   EventKillTimer();
   Print("FxBridgeEA 已停止（原因代碼 ", reason, "）");
  }

//+------------------------------------------------------------------+
void OnTick()
  {
   // 不依賴所掛圖表的 tick：全部工作在 OnTimer 裡做
  }

//+------------------------------------------------------------------+
void OnTimer()
  {
   SampleSpreads();
   if(TimeLocal() < g_backoffUntil)
      return;
   if(g_needHello)
     {
      if(!SendHello())
         return;
     }
   for(int i = 0; i < g_n; i++)
     {
      if(!g_active[i])
         continue;
      for(int b = 0; b < 3; b++)          // 每秒每品種最多發 3 包，免得補發時佔住終端太久
        {
         int r = SendBars(i);
         if(r < 0)
            return;                        // 發送失敗：退避，下次先重新 hello
         if(r == 0)
            break;                         // 沒有要發的了
        }
     }
   if(TimeLocal() - g_lastHb >= InpHeartbeatSec)
     {
      g_lastHb = TimeLocal();
      SendHeartbeat();
     }
  }

//+------------------------------------------------------------------+
//| 點差採樣：每秒一次，按當前正在形成的那根 M1 歸類；那根收盤時入隊        |
//+------------------------------------------------------------------+
void ResetSamples(int i)
  {
   g_sCnt[i] = 0;
   g_sMax[i] = 0;
   g_sSum[i] = 0.0;
   g_sLast[i] = 0;
  }

void SampleSpreads()
  {
   for(int i = 0; i < g_n; i++)
     {
      datetime t0 = iTime(g_sym[i], PERIOD_M1, 0);
      if(t0 <= 0)
         continue;                         // 歷史還沒準備好（錯誤 4066），下一秒再試
      if(g_formT[i] != t0)
        {
         if(g_formT[i] != 0 && g_sCnt[i] > 0)
            QueuePush(i, g_formT[i]);
         g_formT[i] = t0;
         ResetSamples(i);
        }
      int sp = (int)MarketInfo(g_sym[i], MODE_SPREAD);
      if(sp < 0)
         continue;
      g_sCnt[i]++;
      g_sSum[i] += sp;
      if(sp > g_sMax[i])
         g_sMax[i] = sp;
      g_sLast[i] = sp;
     }
  }

void QueuePush(int i, datetime t)
  {
   int base = i * g_Q;
   if(g_qCnt[i] >= g_Q)
     {                                     // 滿了：丟最舊的（那根之後按補發根發，沒有分鐘內點差）
      g_qHead[i] = (g_qHead[i] + 1) % g_Q;
      g_qCnt[i]--;
      g_dropped++;
     }
   int pos = base + (g_qHead[i] + g_qCnt[i]) % g_Q;
   g_qT[pos]   = t;
   g_qC[pos]   = g_sLast[i];
   g_qMx[pos]  = g_sMax[i];
   g_qAvg[pos] = g_sSum[i] / g_sCnt[i];
   g_qN[pos]   = g_sCnt[i];
   g_qOff[pos] = (long)TimeCurrent() - (long)TimeGMT();   // 這根收盤時的「服務器時間 − GMT」原值
   g_qCnt[i]++;
  }

// 隊列裡時間為 t 的記錄位置；沒有返回 -1
int QueueFind(int i, datetime t)
  {
   int base = i * g_Q;
   for(int k = 0; k < g_qCnt[i]; k++)
     {
      int pos = base + (g_qHead[i] + k) % g_Q;
      if(g_qT[pos] == t)
         return(pos);
      if(g_qT[pos] > t)
         return(-1);
     }
   return(-1);
  }

// 丟掉時間 ≤ t 的記錄（已經發出去了）
void QueuePopUpTo(int i, datetime t)
  {
   int base = i * g_Q;
   while(g_qCnt[i] > 0)
     {
      int pos = base + g_qHead[i];
      if(g_qT[pos] > t)
         break;
      g_qHead[i] = (g_qHead[i] + 1) % g_Q;
      g_qCnt[i]--;
     }
  }

int QueueTotal()
  {
   int n = 0;
   for(int i = 0; i < g_n; i++)
      n += g_qCnt[i];
   return(n);
  }

//+------------------------------------------------------------------+
//| JSON 小工具                                                       |
//+------------------------------------------------------------------+
string JsonEscape(const string s)
  {
   string out = "";
   int n = StringLen(s);
   for(int i = 0; i < n; i++)
     {
      ushort ch = StringGetCharacter(s, i);
      if(ch == '"')
         out += "\\\"";
      else
         if(ch == '\\')
            out += "\\\\";
         else
            if(ch < 32)
               out += " ";
            else
               out += ShortToString(ch);
     }
   return(out);
  }

string JStr(const string s)
  {
   return("\"" + JsonEscape(s) + "\"");
  }

string JInt(long v)
  {
   return(IntegerToString(v));
  }

string Envelope()
  {
   string s = "\"proto\":1,\"ea\":" + JStr(EA_VERSION);
   s += ",\"source\":{\"server\":" + JStr(AccountServer()) + ",\"company\":" + JStr(AccountCompany());
   if(InpSourceInstance != "")
      s += ",\"instance\":" + JStr(InpSourceInstance);
   s += "}";
   s += ",\"times\":{\"server\":" + JInt((long)TimeCurrent()) + ",\"gmt\":" + JInt((long)TimeGMT()) +
        ",\"local\":" + JInt((long)TimeLocal()) + "}";
   return(s);
  }

// 回應裡 "need":{"<品種>":<服務器時間>} 的值；沒有這個品種返回 -1
long JsonNeed(const string js, const string sym)
  {
   int p = StringFind(js, "\"need\":");
   if(p < 0)
      return(-1);
   int pOpen = StringFind(js, "{", p);
   if(pOpen < 0)
      return(-1);
   int pClose = StringFind(js, "}", pOpen);
   if(pClose < 0)
      return(-1);
   string key = "\"" + JsonEscape(sym) + "\":";
   int k = StringFind(js, key, pOpen);
   if(k < 0 || k > pClose)
      return(-1);
   string num = "";
   for(int j = k + StringLen(key); j < pClose; j++)
     {
      ushort ch = StringGetCharacter(js, j);
      if(ch == ' ')
         continue;
      if(ch >= '0' && ch <= '9')
         num += ShortToString(ch);
      else
         break;
     }
   if(num == "")
      return(-1);
   return(StringToInteger(num));
  }

//+------------------------------------------------------------------+
//| HTTP：返回狀態碼；連不上 / 超時 / 未允許返回 -1                       |
//+------------------------------------------------------------------+
int Post(const string path, const string body, string &resp)
  {
   char data[];
   char result[];
   string rheaders;
   // StringToCharArray 默認把結尾的 0 也拷進去：去掉它，請求體才是乾淨的 JSON
   int n = StringToCharArray(body, data, 0, WHOLE_ARRAY, CP_UTF8);
   if(n > 0 && data[n - 1] == 0)
      ArrayResize(data, n - 1);
   string headers = "Content-Type: application/json\r\n";
   if(InpToken != "")
      headers += "X-FX-Bridge-Token: " + InpToken + "\r\n";
   ResetLastError();
   int code = WebRequest("POST", g_url + path, headers, InpTimeoutMs, data, result, rheaders);
   if(code == -1)
     {
      int err = GetLastError();
      if(TimeLocal() - g_lastErrPrint >= 60 || g_online)
        {
         g_lastErrPrint = TimeLocal();
         if(err == 4060)
            Print("FxBridgeEA：WebRequest 不被允許（錯誤 4060）。請在「工具→選項→EA 交易」勾選「允許 WebRequest 訪問下列 URL」並加入 ", g_url);
         else
            Print("FxBridgeEA：連不上接收端 ", g_url, "（錯誤 ", err, "），稍後重試");
        }
      resp = "";
      return(-1);
     }
   resp = CharArrayToString(result, 0, WHOLE_ARRAY, CP_UTF8);
   return(code);
  }

void Fail(const string what)
  {
   if(g_online)
      Print("FxBridgeEA：", what, " 失敗，進入重試（之後先重新 hello，按接收端的回覆補發）");
   g_online = false;
   g_needHello = true;
   g_backoffUntil = TimeLocal() + g_backoff;
   g_backoff = (g_backoff >= 30) ? 60 : g_backoff * 2;
  }

void Ok()
  {
   if(!g_online)
      Print("FxBridgeEA：已連上接收端 ", g_url);
   g_online = true;
   g_backoff = 1;
  }

// 回應裡的 need：接收端發現缺口，要求從某根開始補
void ApplyNeed(const string resp)
  {
   datetime lim = TimeCurrent() - InpBackfillDays * 86400;
   for(int i = 0; i < g_n; i++)
     {
      if(!g_active[i])
         continue;
      long nd = JsonNeed(resp, g_sym[i]);
      if(nd <= 0)
         continue;
      datetime t = (datetime)nd;
      if(t < lim)
         t = lim;
      if(g_cursor[i] == 0 || t < g_cursor[i])
        {
         g_cursor[i] = t;
         if(InpVerbose)
            Print("FxBridgeEA：", g_sym[i], " 按接收端要求從 ", TimeToString(t, TIME_DATE | TIME_MINUTES), " 補發");
        }
     }
  }

//+------------------------------------------------------------------+
//| hello：問接收端每個品種收到哪一根了                                  |
//+------------------------------------------------------------------+
bool SendHello()
  {
   string syms = "";
   for(int i = 0; i < g_n; i++)
     {
      if(i > 0)
         syms += ",";
      syms += "{\"sym\":" + JStr(g_sym[i]) + ",\"digits\":" + JInt(g_digits[i]) +
              ",\"point\":" + DoubleToString(g_point[i], g_digits[i]) + "}";
     }
   string body = "{" + Envelope() + ",\"symbols\":[" + syms + "],\"backfill_days\":" + JInt(InpBackfillDays) + "}";
   string resp;
   int code = Post("/bridge/v1/hello", body, resp);
   if(code != 200)
     {
      if(code > 0)
         Print("FxBridgeEA：hello 被拒（HTTP ", code, "）：", resp);
      Fail("hello");
      return(false);
     }
   datetime lim = TimeCurrent() - InpBackfillDays * 86400;
   int n_ok = 0;
   for(int i = 0; i < g_n; i++)
     {
      long nd = JsonNeed(resp, g_sym[i]);
      if(nd < 0)
        {
         if(g_active[i] || g_cursor[i] == 0)
            Print("FxBridgeEA：接收端不收 ", g_sym[i], "（多半是沒在接收端的 symbol_map 裡）：", resp);
         g_active[i] = false;
         continue;
        }
      g_active[i] = true;
      n_ok++;
      datetime t = (nd == 0) ? lim : (datetime)nd;
      g_cursor[i] = (t < lim) ? lim : t;
     }
   g_needHello = false;
   Ok();
   Print("FxBridgeEA：hello 成功，", n_ok, "/", g_n, " 個品種被接收端接受");
   return(true);
  }

//+------------------------------------------------------------------+
//| 發一包 K 線：返回 1 = 發了，0 = 沒有要發的，-1 = 網絡失敗                |
//+------------------------------------------------------------------+
int SendBars(int i)
  {
   string sym = g_sym[i];
   if(g_cursor[i] == 0)
      return(0);
   datetime lim = TimeCurrent() - InpBackfillDays * 86400;
   if(g_cursor[i] < lim)
      g_cursor[i] = lim;
   ResetLastError();
   int total = iBars(sym, PERIOD_M1);
   datetime t0 = iTime(sym, PERIOD_M1, 0);
   if(total <= 1 || t0 <= 0 || GetLastError() == 4066)
      return(0);                           // 歷史在更新，稍後再發
   if(g_cursor[i] >= t0)
      return(0);                           // 沒有已收盤、未發送的根
   datetime oldest = iTime(sym, PERIOD_M1, total - 1);
   int sh = iBarShift(sym, PERIOD_M1, g_cursor[i], false);
   if(sh < 0 || sh > total - 1)
      sh = total - 1;
   if(iTime(sym, PERIOD_M1, sh) < g_cursor[i])
      sh--;                                // iBarShift 給的是不晚於游標的那根；要的是不早於游標的
   if(sh < 1)
      return(0);

   string bars = "";
   int cnt = 0;
   datetime lastT = 0;
   for(int s = sh; s >= 1 && cnt < InpBatchBars; s--)
     {
      datetime t = iTime(sym, PERIOD_M1, s);
      if(t < g_cursor[i] || t <= lastT)
         continue;
      int dg = g_digits[i];
      string b = "{\"t\":" + JInt((long)t) +
                 ",\"o\":" + DoubleToString(iOpen(sym, PERIOD_M1, s), dg) +
                 ",\"h\":" + DoubleToString(iHigh(sym, PERIOD_M1, s), dg) +
                 ",\"l\":" + DoubleToString(iLow(sym, PERIOD_M1, s), dg) +
                 ",\"c\":" + DoubleToString(iClose(sym, PERIOD_M1, s), dg) +
                 ",\"v\":" + JInt((long)iVolume(sym, PERIOD_M1, s));
      int pos = QueueFind(i, t);
      if(pos >= 0)
        {
         b += ",\"bf\":0,\"off\":" + JInt(g_qOff[pos]) +
              ",\"sp\":{\"c\":" + JInt(g_qC[pos]) + ",\"max\":" + JInt(g_qMx[pos]) +
              ",\"avg\":" + DoubleToString(g_qAvg[pos], 2) + ",\"n\":" + JInt(g_qN[pos]) + "}}";
        }
      else
         b += ",\"bf\":1}";
      if(cnt > 0)
         bars += ",";
      bars += b;
      cnt++;
      lastT = t;
     }
   if(cnt == 0)
     {
      g_cursor[i] = t0;
      return(0);
     }
   // range.from：EA 保證「這個時刻起到最後一根」歷史裡有的根全發了；歷史起點晚於游標時從歷史起點算
   datetime rFrom = g_cursor[i];
   if(oldest > rFrom)
      rFrom = oldest;
   if(rFrom > iTime(sym, PERIOD_M1, sh))
      rFrom = iTime(sym, PERIOD_M1, sh);
   string body = "{" + Envelope() + ",\"sym\":" + JStr(sym) + ",\"digits\":" + JInt(g_digits[i]) +
                 ",\"point\":" + DoubleToString(g_point[i], g_digits[i]) +
                 ",\"spread_now\":" + JInt((long)MarketInfo(sym, MODE_SPREAD)) +
                 ",\"range\":{\"from\":" + JInt((long)rFrom) + ",\"to\":" + JInt((long)lastT) + "}" +
                 ",\"bars\":[" + bars + "]}";
   string resp;
   int code = Post("/bridge/v1/bars", body, resp);
   if(code == -1 || code == 401 || code == 403 || code == 429 || code >= 500)
     {
      if(code > 0)
         Print("FxBridgeEA：", sym, " 發送被拒（HTTP ", code, "）：", resp);
      Fail("發送 " + sym);
      return(-1);
     }
   Ok();
   if(code != 200)                         // 其他 4xx：這一包不合格，跳過（接收端記了原因，缺口之後再要）
      Print("FxBridgeEA：", sym, " 這一包被拒（HTTP ", code, "）：", resp);
   else
      if(InpVerbose)
         Print("FxBridgeEA：", sym, " 已發 ", cnt, " 根，到 ", TimeToString(lastT, TIME_DATE | TIME_MINUTES));
   g_cursor[i] = lastT + 60;
   QueuePopUpTo(i, lastT);
   ApplyNeed(resp);
   return(1);
  }

//+------------------------------------------------------------------+
//| 心跳：只發服務器名、公司名、是否連上行情、各品種最新報價時間              |
//| （不發賬號、餘額、持倉、姓名等任何賬戶信息）                            |
//+------------------------------------------------------------------+
void SendHeartbeat()
  {
   string syms = "";
   int k = 0;
   for(int i = 0; i < g_n; i++)
     {
      if(k > 0)
         syms += ",";
      syms += "{\"sym\":" + JStr(g_sym[i]) +
              ",\"tick\":" + JInt((long)MarketInfo(g_sym[i], MODE_TIME)) +
              ",\"bid\":" + DoubleToString(MarketInfo(g_sym[i], MODE_BID), g_digits[i]) +
              ",\"spread\":" + JInt((long)MarketInfo(g_sym[i], MODE_SPREAD)) + "}";
      k++;
     }
   string body = "{" + Envelope() + ",\"connected\":" + (IsConnected() ? "true" : "false") +
                 ",\"queue\":" + JInt(QueueTotal()) + ",\"dropped\":" + JInt(g_dropped) +
                 ",\"symbols\":[" + syms + "]}";
   string resp;
   int code = Post("/bridge/v1/heartbeat", body, resp);
   if(code != 200)
     {
      if(code > 0)
         Print("FxBridgeEA：心跳被拒（HTTP ", code, "）：", resp);
      Fail("心跳");
      return;
     }
   Ok();
   ApplyNeed(resp);
  }
//+------------------------------------------------------------------+
