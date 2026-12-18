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
#property version   "1.03"
#property strict
#property description "只讀 EA：推送 M1 與點差到接收端。不下單、不讀賬號餘額持倉。"

#define EA_VERSION   "1.03"
#define MAX_SYMS     32

//--- 輸入參數
input string InpUrl          = "http://192.168.1.20:8790"; // 接收端地址（本機局域網 IP:端口，不帶路徑）
input string InpToken        = "";                         // 共享令牌（與接收端相同）
input string InpSourceInstance = "";                       // 可選發送端標識；備用終端可填 office-rf65f5l
input string InpSymbols      = "EURUSD,XAUUSD";            // 品種（券商品種名，逗號分隔，可帶後綴）
input bool   InpAutoSyncSymbols = true;                    // 自動從接收端同步採集品種清單
input string InpSymbolSuffix    = "";                      // 可選券商品種後綴（服務端名找不到時嘗試補後綴，如 .m）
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
string   g_symbolsRev = "";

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
   g_Q = InpQueueMax;
   g_symbolsRev = "";

   string initSyms[];
   int initN = 0;
   for(int j = 0; j < k && initN < MAX_SYMS; j++)
     {
      string s = StringTrimRight(StringTrimLeft(parts[j]));
      if(s == "")
         continue;
      string resolved = ResolveBrokerSymbol(s);
      if(resolved == "")
        {
         Print("FxBridgeEA：券商沒有品種 ", s, "（或無法加入市場報價），跳過");
         continue;
        }
      ArrayResize(initSyms, initN + 1);
      initSyms[initN] = resolved;
      initN++;
     }
   bool dummyAdded = false;
   if(initN == 0 || !ApplySymbolList(initSyms, initN, dummyAdded))
     {
      Print("FxBridgeEA：沒有可用的品種，請檢查參數 InpSymbols");
      return(INIT_PARAMETERS_INCORRECT);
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

bool StringEndsWith(const string s, const string suffix)
  {
   int ls = StringLen(s);
   int lf = StringLen(suffix);
   if(lf == 0 || ls < lf)
      return(false);
   return(StringSubstr(s, ls - lf, lf) == suffix);
  }

string ResolveBrokerSymbol(const string raw)
  {
   if(raw == "")
      return("");
   if(SymbolSelect(raw, true))
      return(raw);
   if(InpSymbolSuffix != "" && !StringEndsWith(raw, InpSymbolSuffix))
     {
      string alt = raw + InpSymbolSuffix;
      if(SymbolSelect(alt, true))
         return(alt);
     }
   return("");
  }

int FindSymbolIndex(const string sym)
  {
   for(int i = 0; i < g_n; i++)
     {
      if(g_sym[i] == sym)
         return(i);
     }
   return(-1);
  }

bool SameSymbolList(string &a[], int aN)
  {
   if(aN != g_n)
      return(false);
   for(int i = 0; i < g_n; i++)
     {
      if(a[i] != g_sym[i])
         return(false);
     }
   return(true);
  }

// 切換品種清單並無損遷移既有品種的游標、當前採樣與環形點差隊列
bool ApplySymbolList(string &nextSyms[], int nextN, bool &addedNew)
  {
   addedNew = false;
   if(g_Q <= 0)
      return(false);
   string dedup[];
   int newN = 0;
   for(int j = 0; j < nextN && newN < MAX_SYMS; j++)
     {
      string s = StringTrimRight(StringTrimLeft(nextSyms[j]));
      if(s == "")
         continue;
      bool dup = false;
      for(int d = 0; d < newN; d++)
        {
         if(dedup[d] == s)
           {
            dup = true;
            break;
           }
        }
      if(dup)
         continue;
      ArrayResize(dedup, newN + 1);
      dedup[newN] = s;
      newN++;
     }
   if(newN == 0)
      return(false);

   int      nDigits[];
   double   nPoint[];
   bool     nActive[];
   datetime nCursor[];
   datetime nFormT[];
   int      nSCnt[];
   int      nSMax[];
   double   nSSum[];
   int      nSLast[];
   int      nQHead[];
   int      nQCnt[];
   ArrayResize(nDigits, newN);
   ArrayResize(nPoint, newN);
   ArrayResize(nActive, newN);
   ArrayResize(nCursor, newN);
   ArrayResize(nFormT, newN);
   ArrayResize(nSCnt, newN);
   ArrayResize(nSMax, newN);
   ArrayResize(nSSum, newN);
   ArrayResize(nSLast, newN);
   ArrayResize(nQHead, newN);
   ArrayResize(nQCnt, newN);

   int totalQ = newN * g_Q;
   datetime nQT[];
   int      nQC[];
   int      nQMx[];
   double   nQAvg[];
   int      nQN[];
   long     nQOff[];
   ArrayResize(nQT, totalQ);
   ArrayResize(nQC, totalQ);
   ArrayResize(nQMx, totalQ);
   ArrayResize(nQAvg, totalQ);
   ArrayResize(nQN, totalQ);
   ArrayResize(nQOff, totalQ);

   for(int i = 0; i < newN; i++)
     {
      string sym = dedup[i];
      int oldIdx = FindSymbolIndex(sym);
      if(oldIdx >= 0)
        {
         nDigits[i] = g_digits[oldIdx];
         nPoint[i]  = g_point[oldIdx];
         nActive[i] = g_active[oldIdx];
         nCursor[i] = g_cursor[oldIdx];
         nFormT[i]  = g_formT[oldIdx];
         nSCnt[i]   = g_sCnt[oldIdx];
         nSMax[i]   = g_sMax[oldIdx];
         nSSum[i]   = g_sSum[oldIdx];
         nSLast[i]  = g_sLast[oldIdx];
         nQHead[i]  = g_qHead[oldIdx];
         nQCnt[i]   = g_qCnt[oldIdx];
         int oldBase = oldIdx * g_Q;
         int newBase = i * g_Q;
         for(int q = 0; q < g_Q; q++)
           {
            nQT[newBase + q]   = g_qT[oldBase + q];
            nQC[newBase + q]   = g_qC[oldBase + q];
            nQMx[newBase + q]  = g_qMx[oldBase + q];
            nQAvg[newBase + q] = g_qAvg[oldBase + q];
            nQN[newBase + q]   = g_qN[oldBase + q];
            nQOff[newBase + q] = g_qOff[oldBase + q];
           }
        }
      else
        {
         nDigits[i] = (int)MarketInfo(sym, MODE_DIGITS);
         nPoint[i]  = MarketInfo(sym, MODE_POINT);
         nActive[i] = false;
         nCursor[i] = 0;
         nFormT[i]  = 0;
         nSCnt[i]   = 0;
         nSMax[i]   = 0;
         nSSum[i]   = 0.0;
         nSLast[i]  = 0;
         nQHead[i]  = 0;
         nQCnt[i]   = 0;
         addedNew   = true;
        }
     }

   ArrayResize(g_sym, newN);
   ArrayResize(g_digits, newN);
   ArrayResize(g_point, newN);
   ArrayResize(g_active, newN);
   ArrayResize(g_cursor, newN);
   ArrayResize(g_formT, newN);
   ArrayResize(g_sCnt, newN);
   ArrayResize(g_sMax, newN);
   ArrayResize(g_sSum, newN);
   ArrayResize(g_sLast, newN);
   ArrayResize(g_qHead, newN);
   ArrayResize(g_qCnt, newN);
   ArrayResize(g_qT, totalQ);
   ArrayResize(g_qC, totalQ);
   ArrayResize(g_qMx, totalQ);
   ArrayResize(g_qAvg, totalQ);
   ArrayResize(g_qN, totalQ);
   ArrayResize(g_qOff, totalQ);

   for(int i = 0; i < newN; i++)
     {
      g_sym[i]    = dedup[i];
      g_digits[i] = nDigits[i];
      g_point[i]  = nPoint[i];
      g_active[i] = nActive[i];
      g_cursor[i] = nCursor[i];
      g_formT[i]  = nFormT[i];
      g_sCnt[i]   = nSCnt[i];
      g_sMax[i]   = nSMax[i];
      g_sSum[i]   = nSSum[i];
      g_sLast[i]  = nSLast[i];
      g_qHead[i]  = nQHead[i];
      g_qCnt[i]   = nQCnt[i];
     }
   for(int q = 0; q < totalQ; q++)
     {
      g_qT[q]   = nQT[q];
      g_qC[q]   = nQC[q];
      g_qMx[q]  = nQMx[q];
      g_qAvg[q] = nQAvg[q];
      g_qN[q]   = nQN[q];
      g_qOff[q] = nQOff[q];
     }
   g_n = newN;
   return(true);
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

int JsonSkipWs(const string js, int pos)
  {
   int len = StringLen(js);
   while(pos < len)
     {
      ushort ch = StringGetCharacter(js, pos);
      if(ch == ' ' || ch == '\t' || ch == '\r' || ch == '\n')
         pos++;
      else
         break;
     }
   return(pos);
  }

bool JsonReadString(const string js, int &pos, string &out)
  {
   out = "";
   int len = StringLen(js);
   pos = JsonSkipWs(js, pos);
   if(pos >= len || StringGetCharacter(js, pos) != '"')
      return(false);
   pos++;
   while(pos < len)
     {
      ushort ch = StringGetCharacter(js, pos);
      pos++;
      if(ch == '"')
         return(true);
      if(ch == '\\')
        {
         if(pos >= len)
            return(false);
         ushort esc = StringGetCharacter(js, pos);
         pos++;
         if(esc == '"' || esc == '\\' || esc == '/')
            out += ShortToString(esc);
         else if(esc == 't')
            out += "\t";
         else if(esc == 'n')
            out += "\n";
         else if(esc == 'r')
            out += "\r";
         else
            out += ShortToString(esc);
        }
      else
         out += ShortToString(ch);
     }
   return(false);
  }

// 讀取回應裡的字串字段值（找不到返回空字串）
string JsonStrField(const string js, const string keyLit)
  {
   int p = StringFind(js, keyLit);
   if(p < 0)
      return("");
   int pos = p + StringLen(keyLit);
   string val = "";
   if(!JsonReadString(js, pos, val))
      return("");
   return(val);
  }

// 解析回應裡的 wanted_symbols 字串數組（鍵不存在或格式錯誤返回 -1）
int JsonWantedSymbols(const string js, string &outSyms[])
  {
   ArrayResize(outSyms, 0);
   string key = "\"wanted_symbols\":";
   int p = StringFind(js, key);
   if(p < 0)
      return(-1);
   int len = StringLen(js);
   int pos = JsonSkipWs(js, p + StringLen(key));
   if(pos >= len || StringGetCharacter(js, pos) != '[')
      return(-1);
   pos++;
   int cnt = 0;
   while(pos < len)
     {
      pos = JsonSkipWs(js, pos);
      if(pos >= len)
         return(-1);
      ushort ch = StringGetCharacter(js, pos);
      if(ch == ']')
         return(cnt);
      if(cnt > 0)
        {
         if(ch != ',')
            return(-1);
         pos++;
         pos = JsonSkipWs(js, pos);
         if(pos >= len)
            return(-1);
        }
      string elem = "";
      if(!JsonReadString(js, pos, elem))
         return(-1);
      if(cnt < MAX_SYMS)
        {
         ArrayResize(outSyms, cnt + 1);
         outSyms[cnt] = elem;
         cnt++;
        }
     }
   return(-1);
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

// 依接收端回應的 wanted_symbols / symbols_rev 自動同步品種清單
void SyncWantedSymbols(const string resp, bool fromHello)
  {
   if(!InpAutoSyncSymbols)
      return;
   string rev = JsonStrField(resp, "\"symbols_rev\":");
   if(rev == "" || rev == g_symbolsRev)
      return;
   string rawWanted[];
   int rawN = JsonWantedSymbols(resp, rawWanted);
   if(rawN < 0)
      return;

   string validSyms[];
   int validN = 0;
   for(int j = 0; j < rawN && validN < MAX_SYMS; j++)
     {
      string w = StringTrimRight(StringTrimLeft(rawWanted[j]));
      if(w == "")
         continue;
      string resolved = ResolveBrokerSymbol(w);
      if(resolved == "")
        {
         Print("FxBridgeEA：券商沒有品種 ", w, "，跳過");
         continue;
        }
      bool dup = false;
      for(int d = 0; d < validN; d++)
        {
         if(validSyms[d] == resolved)
           {
            dup = true;
            break;
           }
        }
      if(dup)
         continue;
      ArrayResize(validSyms, validN + 1);
      validSyms[validN] = resolved;
      validN++;
     }

   // 成功解析該版回應即記下版本號，避免券商缺某品種時反覆重發 hello
   g_symbolsRev = rev;

   if(validN == 0)
     {
      Print("FxBridgeEA：服務端品種清單（版本 ", rev, "）在當前券商皆不可用，保留現有 ", g_n, " 個品種");
      return;
     }
   if(SameSymbolList(validSyms, validN))
      return;

   bool addedNew = false;
   if(!ApplySymbolList(validSyms, validN, addedNew))
      return;

   Print("FxBridgeEA：已透過 ", (fromHello ? "hello" : "heartbeat"),
         " 同步服務端品種清單（版本 ", rev, "）：", g_n, " 個品種");
   if(addedNew)
      g_needHello = true;
  }

//+------------------------------------------------------------------+
//| hello：問接收端每個品種收到哪一根了                                  |
//+------------------------------------------------------------------+
bool SendHello()
  {
   string syms = "";
   for(int i = 0; i < g_n; i++)
     {
      if(g_point[i] <= 0)
        {
         g_digits[i] = (int)MarketInfo(g_sym[i], MODE_DIGITS);
         g_point[i]  = MarketInfo(g_sym[i], MODE_POINT);
        }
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
   SyncWantedSymbols(resp, true);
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
   SyncWantedSymbols(resp, false);
  }
//+------------------------------------------------------------------+
