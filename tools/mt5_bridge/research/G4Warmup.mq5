// Reuse the pinned, verification-only reader; never call its credential-free entrypoint.
#define OnStart PreservedVerifierStart
#include "G4Verify.mq5"
#undef OnStart
#include "G4WarmupPins.mqh"

input bool ApprovePrestartUpdate=false;

bool SameRate(const MqlRates &left,const MqlRates &right)
{
   return left.time==right.time && left.open==right.open && left.high==right.high
      && left.low==right.low && left.close==right.close && left.tick_volume==right.tick_volume
      && left.real_volume==right.real_volume && left.spread==right.spread;
}

bool ReadPrestart(string name,string expected,int count,datetime start,MqlRates &rates[])
{
   int handle=FileOpen(G4_WARMUP_FOLDER+name,FILE_READ|FILE_BIN);
   if(handle==INVALID_HANDLE) return false;
   long size=(long)FileSize(handle);
   uchar content[],key[],digest[];
   bool valid=size>0 && size<100000 && FileReadArray(handle,content,0,(int)size)==size;
   FileClose(handle);
   if(!valid || CryptEncode(CRYPT_HASH_SHA256,content,key,digest)!=32) return false;
   string hash="";
   for(int i=0;i<32;i++) hash+=StringFormat("%02x",digest[i]);
   if(hash!=expected) return false;
   handle=FileOpen(G4_WARMUP_FOLDER+name,FILE_READ|FILE_CSV|FILE_ANSI,'\t');
   if(handle==INVALID_HANDLE) return false;
   for(int i=0;i<9;i++) FileReadString(handle);
   ArrayResize(rates,count);
   for(int i=0;i<count;i++)
   {
      string date=FileReadString(handle),clock=FileReadString(handle);
      rates[i].time=StringToTime(date+" "+clock);
      rates[i].open=StringToDouble(FileReadString(handle)); rates[i].high=StringToDouble(FileReadString(handle));
      rates[i].low=StringToDouble(FileReadString(handle)); rates[i].close=StringToDouble(FileReadString(handle));
      rates[i].tick_volume=StringToInteger(FileReadString(handle)); rates[i].real_volume=StringToInteger(FileReadString(handle));
      rates[i].spread=(int)StringToInteger(FileReadString(handle));
      if(rates[i].time!=start+i*60 || rates[i].time>=G4_TESTER_START
         || rates[i].open<=0 || rates[i].close<=0 || rates[i].low<=0
         || rates[i].high<MathMax(rates[i].open,rates[i].close)
         || rates[i].low>MathMin(rates[i].open,rates[i].close))
      { FileClose(handle); return false; }
   }
   valid=FileIsEnding(handle); FileClose(handle); return valid;
}

bool ReadCurrent(MqlRates &rates[],MqlTick &ticks[])
{
   ArraySetAsSeries(rates,false); ArraySetAsSeries(ticks,false);
   ResetLastError();
   int count=CopyRates(G4_SYMBOL,PERIOD_M1,(datetime)0,(datetime)32503680000,rates);
   if(count<0) { PrintFormat("G4_PRESTART_FAIL CopyRates error=%d",GetLastError()); return false; }
   ResetLastError();
   count=CopyTicksRange(G4_SYMBOL,ticks,COPY_TICKS_ALL,0,(ulong)LONG_MAX);
   if(count!=G4_TICKS) { PrintFormat("G4_PRESTART_FAIL CopyTicksRange count=%d error=%d",count,GetLastError()); return false; }
   return true;
}

void OnStart()
{
   bool custom=false;
   if(!ApprovePrestartUpdate) { Print("G4_PRESTART_APPROVAL_REQUIRED; no writes"); return; }
   if(MQLInfoInteger(MQL_TESTER) || TerminalInfoInteger(TERMINAL_CONNECTED)
      || TerminalInfoInteger(TERMINAL_TRADE_ALLOWED) || TerminalInfoInteger(TERMINAL_COMMUNITY_ACCOUNT)
      || (AccountInfoInteger(ACCOUNT_LOGIN)!=0 && AccountInfoInteger(ACCOUNT_TRADE_MODE)!=ACCOUNT_TRADE_MODE_DEMO)
      || !SymbolExist(G4_SYMBOL,custom) || !custom
      || SymbolInfoInteger(G4_SYMBOL,SYMBOL_TRADE_MODE)!=SYMBOL_TRADE_MODE_DISABLED)
   { Print("G4_PRESTART_FAIL offline DEMO/custom Trade Disabled required"); return; }
   if(!Pin("bars.tsv",G4_BAR_PIN) || !Pin("ticks.tsv",G4_TICK_PIN))
   { Print("G4_PRESTART_FAIL original source pin; no writes"); return; }
   MqlRates source[],before[],warmup[],after[],preserved[],prior[],baseline[];
   MqlTick source_ticks[],before_ticks[],after_ticks[];
   G4ReadbackComparison comparison;
   if(!ReadBars(source) || !ReadTicks(source_ticks)
      || !ReadPrestart("prestart.tsv",G4_WARMUP_SHA256,G4_WARMUP_BARS,G4_WARMUP_START,warmup)
      || (G4_PRIOR_BARS>0 && !ReadPrestart("preserved_prestart.tsv",G4_PRIOR_PIN,G4_PRIOR_BARS,G4_PRIOR_START,prior))
      || !VerifyConfiguration() || !ReadCurrent(before,before_ticks))
   { Print("G4_PRESTART_FAIL original readback/input; no writes or retry"); return; }
   if(ArraySize(before)<G4_PRIOR_BARS+G4_BARS)
   { Print("G4_PRESTART_FAIL prior/original history missing; no writes"); return; }
   for(int i=0;i<G4_PRIOR_BARS;i++)
      if(!SameRate(prior[i],before[i]))
      { PrintFormat("G4_PRESTART_FAIL preserved prestart index=%d; no writes",i); return; }
   ArrayCopy(baseline,before,0,G4_PRIOR_BARS);
   if(!CompareHistory(source,source_ticks,baseline,before_ticks,comparison))
   { Print("G4_PRESTART_FAIL original readback; no writes"); return; }
   // Only the separately pinned prior supplement is allowed before the original archive.
   for(int i=G4_PRIOR_BARS;i<ArraySize(before);i++)
      if(before[i].time<G4_TESTER_START)
      { Print("G4_PRESTART_FAIL earlier history already exists; preserve, no retry"); return; }
   for(int i=0;i<G4_WARMUP_BARS;i++)
      if(warmup[i].time>=before[0].time)
      { Print("G4_PRESTART_FAIL overlap; no writes"); return; }
   ResetLastError();
   int updated=CustomRatesUpdate(G4_SYMBOL,warmup,G4_WARMUP_BARS);
   int update_error=GetLastError();
   if(updated!=G4_WARMUP_BARS)
   { PrintFormat("G4_PRESTART_FAIL CustomRatesUpdate count=%d error=%d; preserve partial, NO_RETRY",updated,update_error); return; }
   if(!ReadCurrent(after,after_ticks) || ArraySize(after)!=ArraySize(before)+G4_WARMUP_BARS)
   { Print("G4_PRESTART_FAIL after count; preserve, NO_RETRY"); return; }
   for(int i=0;i<G4_WARMUP_BARS;i++)
      if(!SameRate(warmup[i],after[i]))
      { PrintFormat("G4_PRESTART_FAIL warmup readback index=%d; NO_RETRY",i); return; }
   ArrayResize(preserved,ArraySize(before));
   for(int i=0;i<ArraySize(before);i++)
   {
      preserved[i]=after[i+G4_WARMUP_BARS];
      if(!SameRate(before[i],preserved[i]))
      { PrintFormat("G4_PRESTART_FAIL preserved bar index=%d; NO_RETRY",i); return; }
   }
   for(int i=0;i<G4_TICKS;i++)
      if(after_ticks[i].time!=before_ticks[i].time || after_ticks[i].time_msc!=before_ticks[i].time_msc
         || after_ticks[i].bid!=before_ticks[i].bid || after_ticks[i].ask!=before_ticks[i].ask
         || after_ticks[i].last!=before_ticks[i].last || after_ticks[i].flags!=before_ticks[i].flags
         || after_ticks[i].volume!=before_ticks[i].volume || after_ticks[i].volume_real!=before_ticks[i].volume_real)
      { PrintFormat("G4_PRESTART_FAIL preserved tick index=%d; NO_RETRY",i); return; }
   ArrayFree(baseline);
   ArrayCopy(baseline,preserved,0,G4_PRIOR_BARS);
   if(!CompareHistory(source,source_ticks,baseline,after_ticks,comparison) || !VerifyConfiguration())
   { Print("G4_PRESTART_FAIL source/configuration after update; NO_RETRY"); return; }
   PrintFormat("G4_PRESTART_DATA_MATCH added=%d preserved_prestart=%d original_source_bars=%d preserved_native_bars=%d total_native_bars=%d ticks=%d; financial/Tester NOT_CERTIFIED",
      G4_WARMUP_BARS,G4_PRIOR_BARS,G4_BARS,ArraySize(before),ArraySize(after),G4_TICKS);
}
