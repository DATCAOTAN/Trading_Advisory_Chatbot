// G4 FINANCIAL RESEARCH PROFILE - CURRENT BROKER SNAPSHOT ONLY.
// Standalone MQL5 service for isolated G3 research terminal. No OrderSend, no trades.
// G4 CAPTURE symbol is never modified. Never retry after a partial target creation.
#property strict
#property service
#property version "1.00"

input bool ApproveNewResearchProfile=false;

#define G4_SOURCE_SYMBOL "XAUUSD_G4Rf0386d9a"
#define G4_BROKER_ORIGIN "XAUUSDm"
#define G4_FINANCIAL_TARGET "XAUUSD_G4FIN_f8a7d0a0"
#define G4_SOURCE_BARS 546
#define G4_SOURCE_TICKS 63156

bool RefInt(const ENUM_SYMBOL_INFO_INTEGER property,const long expected)
{
   long actual=0;
   ResetLastError();
   bool read=SymbolInfoInteger(G4_BROKER_ORIGIN,property,actual);
   bool match=read && actual==expected;
   PrintFormat("G4_FIN_REF_I prop=%s actual=%I64d expected=%I64d read=%d match=%d error=%d",
      EnumToString(property),actual,expected,(int)read,(int)match,GetLastError());
   return match;
}

bool RefNum(const ENUM_SYMBOL_INFO_DOUBLE property,const double expected)
{
   double actual=0;
   ResetLastError();
   bool read=SymbolInfoDouble(G4_BROKER_ORIGIN,property,actual);
   bool match=read && MathIsValidNumber(actual) && actual==expected;
   PrintFormat("G4_FIN_REF_D prop=%s actual=%.12g expected=%.12g read=%d match=%d error=%d",
      EnumToString(property),actual,expected,(int)read,(int)match,GetLastError());
   return match;
}

bool RefText(const ENUM_SYMBOL_INFO_STRING property,const string expected)
{
   string actual="";
   ResetLastError();
   bool read=SymbolInfoString(G4_BROKER_ORIGIN,property,actual);
   bool match=read && actual==expected;
   PrintFormat("G4_FIN_REF_S prop=%s actual=%s expected=%s read=%d match=%d error=%d",
      EnumToString(property),actual,expected,(int)read,(int)match,GetLastError());
   return match;
}

bool SameInt(const ENUM_SYMBOL_INFO_INTEGER property)
{
   long ref_value=0,actual=0;
   ResetLastError();
   bool reference=SymbolInfoInteger(G4_BROKER_ORIGIN,property,ref_value);
   int reference_error=GetLastError();
   ResetLastError();
   bool candidate=SymbolInfoInteger(G4_FINANCIAL_TARGET,property,actual);
   int candidate_error=GetLastError();
   bool read=reference && candidate;
   bool match=read && ref_value==actual;
   PrintFormat("G4_FIN_CLONE_I prop=%s reference=%I64d candidate=%I64d match=%d errors=%d/%d",
      EnumToString(property),ref_value,actual,(int)match,reference_error,candidate_error);
   return match;
}

bool SameNum(const ENUM_SYMBOL_INFO_DOUBLE property)
{
   double ref_value=0,actual=0;
   ResetLastError();
   bool reference=SymbolInfoDouble(G4_BROKER_ORIGIN,property,ref_value);
   int reference_error=GetLastError();
   ResetLastError();
   bool candidate=SymbolInfoDouble(G4_FINANCIAL_TARGET,property,actual);
   int candidate_error=GetLastError();
   bool read=reference && candidate;
   bool match=read && MathIsValidNumber(ref_value) && MathIsValidNumber(actual) && ref_value==actual;
   PrintFormat("G4_FIN_CLONE_D prop=%s reference=%.12g candidate=%.12g match=%d errors=%d/%d",
      EnumToString(property),ref_value,actual,(int)match,reference_error,candidate_error);
   return match;
}

bool SameText(const ENUM_SYMBOL_INFO_STRING property)
{
   string ref_value="",actual="";
   ResetLastError();
   bool reference=SymbolInfoString(G4_BROKER_ORIGIN,property,ref_value);
   int reference_error=GetLastError();
   ResetLastError();
   bool candidate=SymbolInfoString(G4_FINANCIAL_TARGET,property,actual);
   int candidate_error=GetLastError();
   bool read=reference && candidate;
   bool match=read && ref_value==actual;
   PrintFormat("G4_FIN_CLONE_S prop=%s reference=%s candidate=%s match=%d errors=%d/%d",
      EnumToString(property),ref_value,actual,(int)match,reference_error,candidate_error);
   return match;
}

bool SameMarginRate(ENUM_ORDER_TYPE type)
{
   double initial_ref=0,maintenance_ref=0,initial_target=0,maintenance_target=0;
   ResetLastError();
   bool reference=SymbolInfoMarginRate(G4_BROKER_ORIGIN,type,initial_ref,maintenance_ref);
   int reference_error=GetLastError();
   ResetLastError();
   bool target=SymbolInfoMarginRate(G4_FINANCIAL_TARGET,type,initial_target,maintenance_target);
   int target_error=GetLastError();
   bool match=reference && target && MathIsValidNumber(initial_ref) && MathIsValidNumber(maintenance_ref)
      && initial_ref==initial_target && maintenance_ref==maintenance_target;
   PrintFormat("G4_FIN_MARGIN_RATE type=%s reference=%.12g/%.12g candidate=%.12g/%.12g match=%d errors=%d/%d",
      EnumToString(type),initial_ref,maintenance_ref,initial_target,maintenance_target,(int)match,reference_error,target_error);
   return match;
}

bool SameSessions(bool trade)
{
   for(int day=0;day<7;day++)
   {
      bool ended=false;
      for(uint index=0;index<32;index++)
      {
         datetime ref_start=0,ref_end=0,target_start=0,target_end=0;
         ResetLastError();
         bool reference=trade ? SymbolInfoSessionTrade(G4_BROKER_ORIGIN,(ENUM_DAY_OF_WEEK)day,index,ref_start,ref_end)
                              : SymbolInfoSessionQuote(G4_BROKER_ORIGIN,(ENUM_DAY_OF_WEEK)day,index,ref_start,ref_end);
         int reference_error=GetLastError();
         ResetLastError();
         bool target=trade ? SymbolInfoSessionTrade(G4_FINANCIAL_TARGET,(ENUM_DAY_OF_WEEK)day,index,target_start,target_end)
                           : SymbolInfoSessionQuote(G4_FINANCIAL_TARGET,(ENUM_DAY_OF_WEEK)day,index,target_start,target_end);
         int target_error=GetLastError();
         if(!reference && !target && reference_error==4307 && target_error==4307) { ended=true; break; }
         if(!reference || !target || ref_start!=target_start || ref_end!=target_end)
         {
            PrintFormat("G4_FIN_SESSION_FAIL trade=%d day=%d index=%u reference=%I64d/%I64d candidate=%I64d/%I64d errors=%d/%d",
               (int)trade,day,index,(long)ref_start,(long)ref_end,(long)target_start,(long)target_end,reference_error,target_error);
            return false;
         }
      }
      if(!ended) { Print("G4_FIN_SESSION_UNSUPPORTED count>=32; no assumption of completeness"); return false; }
   }
   return true;
}

// Generated only from the host-pinned current snapshot by existing G4 preparation tooling.
#include "G4FinancialProfilePins.mqh"

bool SameSourceHistory(string symbol,MqlRates &bars[], MqlTick &ticks[],bool preserve_native=false)
{
   MqlRates copied_bars[];
   MqlTick copied_ticks[];
   ArraySetAsSeries(copied_bars,false);
   ArraySetAsSeries(copied_ticks,false);
   int b=CopyRates(symbol,PERIOD_M1,(datetime)0,(datetime)32503680000,copied_bars);
   int t=CopyTicksRange(symbol,copied_ticks,COPY_TICKS_ALL,0,(ulong)LONG_MAX);
   if(b!=G4_SOURCE_BARS || t!=G4_SOURCE_TICKS)
   {
      PrintFormat("G4_FIN_HISTORY_FAIL bars=%d expected=%d ticks=%d expected=%d",
         b,G4_SOURCE_BARS,t,G4_SOURCE_TICKS);
      return false;
   }
   for(int i=0;i<b;i++)
      if(copied_bars[i].time!=bars[i].time || copied_bars[i].open!=bars[i].open
         || copied_bars[i].high!=bars[i].high || copied_bars[i].low!=bars[i].low
         || copied_bars[i].close!=bars[i].close || copied_bars[i].tick_volume!=bars[i].tick_volume
         || copied_bars[i].real_volume!=bars[i].real_volume || copied_bars[i].spread!=bars[i].spread)
      {
         PrintFormat("G4_FIN_HISTORY_FAIL bar=%d",i); return false;
      }
   // Custom-symbol tick flags and unavailable volume are not claimed identical.
   for(int i=0;i<t;i++)
      if(copied_ticks[i].time!=ticks[i].time || copied_ticks[i].time_msc!=ticks[i].time_msc
         || copied_ticks[i].bid!=ticks[i].bid || copied_ticks[i].ask!=ticks[i].ask
         || copied_ticks[i].last!=ticks[i].last
         || (preserve_native && (copied_ticks[i].flags!=ticks[i].flags || copied_ticks[i].volume!=ticks[i].volume
                                 || copied_ticks[i].volume_real!=ticks[i].volume_real)))
      {
         PrintFormat("G4_FIN_HISTORY_FAIL tick=%d",i); return false;
      }
   return true;
}

void OnStart()
{
   Print("G4_FIN_PROFILE_BEGIN; research-only; current snapshot is NOT historical certification");
   PrintFormat("G4_FIN_PROFILE_PINS snapshot=%s capture_comparison=%s",G4_FINANCIAL_SNAPSHOT_SHA256,G4_FINANCIAL_COMPARISON_SHA256);
   if(!ApproveNewResearchProfile)
   {
      Print("G4_FIN_PROFILE_APPROVAL_REQUIRED; no mutation"); return;
   }
   if(MQLInfoInteger(MQL_TESTER) || MQLInfoInteger(MQL_OPTIMIZATION)
      || TerminalInfoInteger(TERMINAL_CONNECTED) || TerminalInfoInteger(TERMINAL_COMMUNITY_ACCOUNT)
      || TerminalInfoInteger(TERMINAL_TRADE_ALLOWED)
      || (AccountInfoInteger(ACCOUNT_LOGIN)!=0 && AccountInfoInteger(ACCOUNT_TRADE_MODE)!=ACCOUNT_TRADE_MODE_DEMO))
   {
      Print("G4_FIN_PROFILE_BLOCKED: separate research terminal with Algo Trading OFF required"); return;
   }
   bool source_custom=false, origin_custom=true, target_custom=false;
   if(!SymbolExist(G4_SOURCE_SYMBOL,source_custom) || !source_custom
      || !SymbolExist(G4_BROKER_ORIGIN,origin_custom) || origin_custom)
   {
      Print("G4_FIN_PROFILE_BLOCKED: required CAPTURE/broker origin missing or wrong type"); return;
   }
   if(SymbolExist(G4_FINANCIAL_TARGET,target_custom))
   {
      Print("G4_FIN_PROFILE_TARGET_EXISTS: preserve existing candidate, do not retry"); return;
   }
   long source_mode=0,origin_mode=0;
   if(!SymbolInfoInteger(G4_SOURCE_SYMBOL,SYMBOL_TRADE_MODE,source_mode)
      || source_mode!=SYMBOL_TRADE_MODE_DISABLED
      || !SymbolInfoInteger(G4_BROKER_ORIGIN,SYMBOL_TRADE_MODE,origin_mode)
      || origin_mode!=SYMBOL_TRADE_MODE_FULL || !ReferenceMatchesSnapshot())
   {
      Print("G4_FIN_PROFILE_BLOCKED: CAPTURE safety or reference financial snapshot mismatch"); return;
   }
   MqlRates bars[];
   MqlTick ticks[];
   ArraySetAsSeries(bars,false);
   ArraySetAsSeries(ticks,false);
   int b=CopyRates(G4_SOURCE_SYMBOL,PERIOD_M1,(datetime)0,(datetime)32503680000,bars);
   int t=CopyTicksRange(G4_SOURCE_SYMBOL,ticks,COPY_TICKS_ALL,0,(ulong)LONG_MAX);
   if(b!=G4_SOURCE_BARS || t!=G4_SOURCE_TICKS)
   {
      PrintFormat("G4_FIN_PROFILE_BLOCKED: source bars=%d ticks=%d required=%d/%d",
         b,t,G4_SOURCE_BARS,G4_SOURCE_TICKS); return;
   }
   for(int i=1;i<b;i++)
      if(bars[i].time<=bars[i-1].time)
      { Print("G4_FIN_PROFILE_BLOCKED: source bar order"); return; }
   for(int i=1;i<t;i++)
      if(ticks[i].time_msc<ticks[i-1].time_msc)
      { Print("G4_FIN_PROFILE_BLOCKED: source tick order"); return; }
   // Critical: never modify G4_SOURCE_SYMBOL and never import until properties are final.
   ResetLastError();
   if(!CustomSymbolCreate(G4_FINANCIAL_TARGET,"G4Financial",G4_BROKER_ORIGIN))
   {
      PrintFormat("G4_FIN_PROFILE_CREATE_FAILED error=%d",GetLastError()); return;
   }
   if(!SymbolSelect(G4_FINANCIAL_TARGET,true))
   {
      Print("G4_FIN_PROFILE_PARTIAL: select failed, do not retry or delete target"); return;
   }
   // Do not rewrite cloned financial properties or derived currencies to force a match.
   const string description="G4 FINANCIAL RESEARCH; CURRENT BROKER SNAPSHOT; HISTORICAL NOT CERTIFIED";
   ResetLastError();
   if(!CustomSymbolSetString(G4_FINANCIAL_TARGET,SYMBOL_DESCRIPTION,description))
   {
      PrintFormat("G4_FIN_PROFILE_PARTIAL api=CustomSymbolSetString property=SYMBOL_DESCRIPTION value=%s error=%d; no retry",description,GetLastError()); return;
   }
   // Platform may derive margin currency from the custom symbol name. Do not conceal mismatch.
   if(!ReferenceMatchesSnapshot() || !FinancialReadback())
   {
      Print("G4_FIN_PROFILE_BLOCKED: financial clone mismatch; preserve target, no history write"); return;
   }
   // Order is deliberate: tick history first, then authoritative source bars.
   ResetLastError();
   int written_ticks=CustomTicksReplace(G4_FINANCIAL_TARGET,ticks[0].time_msc,
      ticks[t-1].time_msc,ticks);
   if(written_ticks!=G4_SOURCE_TICKS)
   {
      PrintFormat("G4_FIN_PROFILE_PARTIAL: ticks=%d expected=%d err=%d; NO RETRY",
         written_ticks,G4_SOURCE_TICKS,GetLastError()); return;
   }
   ResetLastError();
   int written_bars=CustomRatesReplace(G4_FINANCIAL_TARGET,bars[0].time,bars[b-1].time,bars);
   if(written_bars!=G4_SOURCE_BARS)
   {
      PrintFormat("G4_FIN_PROFILE_PARTIAL: bars=%d expected=%d err=%d; NO RETRY",
         written_bars,G4_SOURCE_BARS,GetLastError()); return;
   }
   if(!SameSourceHistory(G4_FINANCIAL_TARGET,bars,ticks) || !SameSourceHistory(G4_SOURCE_SYMBOL,bars,ticks,true)
      || !ReferenceMatchesSnapshot() || !FinancialReadback())
   {
      Print("G4_FIN_PROFILE_INCONCLUSIVE: post-copy data/spec mismatch; do not retry"); return;
   }
   PrintFormat("G4_FIN_PROFILE_CANDIDATE_MATCH source=%s target=%s bars=%d ticks=%d",
      G4_SOURCE_SYMBOL,G4_FINANCIAL_TARGET,G4_SOURCE_BARS,G4_SOURCE_TICKS);
   Print("G4_FIN_PROFILE_LIMITS: CURRENT_SNAPSHOT_ONLY; historical margin/clock/swap NOT_CERTIFIED;");
   Print("G4_FIN_PROFILE_LIMITS: FULL_BACKTEST_NOT_AUTHORIZED; no trades, no Tester, no receipt");
}

