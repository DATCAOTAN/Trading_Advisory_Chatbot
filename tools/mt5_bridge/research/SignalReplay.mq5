#property strict
#property version "1.30"
#property tester_file "replay_schedule.csv"
#include "ParityDecimal.mqh"

input bool ApprovedResearchReplay=false;
input bool CaptureOnly=false;

struct Signal { long time; int index; string action; int triggered; };
Signal schedule[];
int cursor=0, replay_output_handle=INVALID_HANDLE, replay_price_digits=0, money_digits=0;
long start_ms=0,end_ms=0,offset_ms=0,max_delay=0,last_tick=-1;
string side;
double volume,stop,target,risk_cap,risk_fraction,replay_point_size;
double replay_tick,commission_per_lot,slippage_points;
bool relative_bracket=false;
bool continuous_replay=false,boundary_recorded=false;
bool position_open_at_end=false;
long split_ms=0;
string stop_distance,target_distance;
bool failed=false,started=false,finished=false;

bool TesterOnly()
{
   return MQLInfoInteger(MQL_TESTER) && !MQLInfoInteger(MQL_OPTIMIZATION) && !MQLInfoInteger(MQL_FORWARD);
}

bool ReadSchedule(int f,int count)
{
   if(count<1 || count>100000 || ArrayResize(schedule,count)!=count) return false;
   for(int i=0;i<count;i++)
   {
      schedule[i].time=1000*(long)FileReadNumber(f);
      schedule[i].index=(int)FileReadNumber(f);
      schedule[i].action=FileReadString(f);
      schedule[i].triggered=(int)FileReadNumber(f);
      if(schedule[i].index!=i || schedule[i].time<=start_ms || schedule[i].time>end_ms
         || (i>0 && schedule[i].time<schedule[i-1].time)
         || (schedule[i].action!="ENTRY" && schedule[i].action!="EXIT")
         || schedule[i].triggered<0 || schedule[i].triggered>1) return false;
   }
   return FileReadString(f)=="END" && FileIsEnding(f);
}

int OnInit()
{
   if(!TesterOnly() || !ApprovedResearchReplay) return INIT_FAILED;
   int f=FileOpen("replay_schedule.csv",FILE_READ|FILE_CSV|FILE_ANSI,',');
   if(f==INVALID_HANDLE) return INIT_FAILED;
   string schema=FileReadString(f), job=FileReadString(f), part=FileReadString(f);
   string symbol=FileReadString(f);
   int seconds=(int)FileReadNumber(f);
   start_ms=1000*(long)FileReadNumber(f); end_ms=1000*(long)FileReadNumber(f);
   if(schema=="SIGNAL_CAPTURE_V1")
   {
      split_ms=1000*(long)FileReadNumber(f);
      int capture_count=(int)FileReadNumber(f);
      if(!CaptureOnly || !SymbolInfoInteger(_Symbol,SYMBOL_CUSTOM) || symbol!=_Symbol
         || part!="CONTINUOUS" || StringLen(job)!=64 || seconds!=PeriodSeconds(_Period)
         || start_ms<=0 || split_ms<=start_ms || split_ms>=end_ms || !ReadSchedule(f,capture_count))
      { FileClose(f); return INIT_PARAMETERS_INCORRECT; }
      FileClose(f);
      continuous_replay=true; offset_ms=0; // Explicit custom-import epoch identity, not broker timezone evidence.
      replay_price_digits=(int)SymbolInfoInteger(_Symbol,SYMBOL_DIGITS);
      replay_point_size=SymbolInfoDouble(_Symbol,SYMBOL_POINT);
      if(replay_point_size<=0) return INIT_PARAMETERS_INCORRECT;
      replay_output_handle=FileOpen("replay_result.csv",FILE_WRITE|FILE_CSV|FILE_ANSI,',');
      if(replay_output_handle==INVALID_HANDLE) return INIT_FAILED;
      FileWrite(replay_output_handle,"CAPTURE_META",job,part,(int)TerminalInfoInteger(TERMINAL_BUILD),symbol,DoubleToString(replay_point_size,replay_price_digits),replay_price_digits);
      return INIT_SUCCEEDED;
   }
   if(CaptureOnly) { FileClose(f); return INIT_PARAMETERS_INCORRECT; }
   offset_ms=1000*(long)FileReadNumber(f); side=FileReadString(f);
   volume=FileReadNumber(f); stop_distance=FileReadString(f); target_distance=FileReadString(f);
   stop=StringToDouble(stop_distance); target=StringToDouble(target_distance);
   risk_cap=FileReadNumber(f); max_delay=(long)FileReadNumber(f);
   string currency=FileReadString(f);
   double deviation=FileReadNumber(f);
   risk_fraction=FileReadNumber(f);
   int count=(int)FileReadNumber(f);
   continuous_replay=schema=="SIGNAL_REPLAY_V3";
   relative_bracket=schema=="SIGNAL_REPLAY_V2" || continuous_replay;
   if(relative_bracket)
   {
      replay_tick=FileReadNumber(f);
      double expected_point=FileReadNumber(f),expected_stops=FileReadNumber(f);
      double minimum=FileReadNumber(f),maximum=FileReadNumber(f),step=FileReadNumber(f);
      double value=FileReadNumber(f);
      commission_per_lot=FileReadNumber(f); slippage_points=FileReadNumber(f);
      if(side!="BUY" || replay_tick<=0 || expected_point<=0 || expected_stops<0
         || minimum<=0 || maximum<minimum || step<=0 || value<=0
         || !MathIsValidNumber(commission_per_lot) || !MathIsValidNumber(slippage_points)
         || commission_per_lot<0 || slippage_points<0
         || replay_tick!=SymbolInfoDouble(_Symbol,SYMBOL_TRADE_TICK_SIZE)
         || expected_point!=SymbolInfoDouble(_Symbol,SYMBOL_POINT)
         || expected_stops!=(double)SymbolInfoInteger(_Symbol,SYMBOL_TRADE_STOPS_LEVEL)
         || minimum!=SymbolInfoDouble(_Symbol,SYMBOL_VOLUME_MIN)
         || maximum!=SymbolInfoDouble(_Symbol,SYMBOL_VOLUME_MAX)
         || step!=SymbolInfoDouble(_Symbol,SYMBOL_VOLUME_STEP)
         || value!=SymbolInfoDouble(_Symbol,SYMBOL_TRADE_TICK_VALUE)
         || volume<minimum || volume>maximum
         || DCmp(DMul(DIntegral(DDiv(DFloat(volume),DFloat(step)),false),DFloat(step)),DFloat(volume))!=0
         || DRead(stop_distance)=="" || DRead(target_distance)=="")
      { FileClose(f); return INIT_PARAMETERS_INCORRECT; }
   }
   if(continuous_replay)
   {
      split_ms=1000*(long)FileReadNumber(f);
      if(part!="CONTINUOUS" || split_ms<=start_ms || split_ms>=end_ms)
      { FileClose(f); return INIT_PARAMETERS_INCORRECT; }
   }
   replay_point_size=SymbolInfoDouble(_Symbol,SYMBOL_POINT);
   replay_price_digits=(int)SymbolInfoInteger(_Symbol,SYMBOL_DIGITS);
   money_digits=(int)AccountInfoInteger(ACCOUNT_CURRENCY_DIGITS);
   if((schema!="SIGNAL_REPLAY_V1" && !relative_bracket) || StringLen(job)!=64
      || (continuous_replay?part!="CONTINUOUS":(part!="IS" && part!="OOS"))
      || symbol!=_Symbol || seconds!=PeriodSeconds(_Period) || start_ms<=0 || end_ms<=start_ms
      || MathAbs(offset_ms)>86400000 || (side!="BUY" && side!="SELL")
      || volume<=0 || stop<=0 || target<=0 || risk_cap<=0 || replay_point_size<=0 || max_delay<=0
      || currency!=AccountInfoString(ACCOUNT_CURRENCY) || deviation!=0 || risk_fraction<=0 || risk_fraction>1
      || !(SymbolInfoInteger(_Symbol,SYMBOL_FILLING_MODE)&SYMBOL_FILLING_FOK))
   { FileClose(f); return INIT_PARAMETERS_INCORRECT; }
   if(!ReadSchedule(f,count)) { FileClose(f); return INIT_PARAMETERS_INCORRECT; }
   FileClose(f);
   replay_output_handle=FileOpen("replay_result.csv",FILE_WRITE|FILE_CSV|FILE_ANSI,',');
   if(replay_output_handle==INVALID_HANDLE) return INIT_FAILED;
   FileWrite(replay_output_handle,"META",job,part,(int)TerminalInfoInteger(TERMINAL_BUILD),currency,DoubleToString(replay_point_size,replay_price_digits),
             AccountInfoInteger(ACCOUNT_LEVERAGE));
   return INIT_SUCCEEDED;
}

string Money(double value) { return DoubleToString(value,money_digits); }

bool WriteState(string label,const MqlTick &tick,long now)
{
   if(OrdersTotal()!=0 || PositionsTotal()>1) return false;
   bool positioned=PositionSelect(_Symbol);
   if(PositionsTotal()!=(positioned?1:0)) return false;
   FileWrite(replay_output_handle,"STATE",label,now,DoubleToString(tick.bid,replay_price_digits),DoubleToString(tick.ask,replay_price_digits),
      Money(AccountInfoDouble(ACCOUNT_EQUITY)),positioned?PositionGetInteger(POSITION_IDENTIFIER):0,
      positioned?(PositionGetInteger(POSITION_TYPE)==POSITION_TYPE_BUY?"BUY":"SELL"):"NONE",
      positioned?PositionGetInteger(POSITION_TIME_MSC)-offset_ms:0,
      DoubleToString(positioned?PositionGetDouble(POSITION_PRICE_OPEN):0,replay_price_digits),
      DoubleToString(positioned?PositionGetDouble(POSITION_VOLUME):0,8),
      DoubleToString(positioned?PositionGetDouble(POSITION_SL):0,replay_price_digits),
      DoubleToString(positioned?PositionGetDouble(POSITION_TP):0,replay_price_digits),
      Money(positioned?PositionGetDouble(POSITION_PROFIT):0),Money(positioned?PositionGetDouble(POSITION_SWAP):0));
   return true;
}

bool Submit(const Signal &signal,const MqlTick &tick)
{
   if(CaptureOnly || !TesterOnly() || !ApprovedResearchReplay || OrdersTotal()!=0 || PositionsTotal()>1) return false;
   bool opening=signal.action=="ENTRY";
   if(opening==PositionSelect(_Symbol)) return true; // Explicit flat-only entry / positioned-only exit policy.
   if(PositionsTotal()!=(opening?0:1)) return false;
   MqlTradeRequest request={};
   MqlTradeResult result={};
   MqlTradeCheckResult check={};
   request.action=TRADE_ACTION_DEAL;
   request.symbol=_Symbol;
   request.type=(opening==(side=="BUY"))?ORDER_TYPE_BUY:ORDER_TYPE_SELL;
   request.price=request.type==ORDER_TYPE_BUY?tick.ask:tick.bid;
   request.volume=opening?volume:PositionGetDouble(POSITION_VOLUME);
   request.type_filling=ORDER_FILLING_FOK;
   double budget=MathMin(risk_cap,AccountInfoDouble(ACCOUNT_EQUITY)*risk_fraction);
   double modeled_cost=0;
   if(opening)
   {
      if(relative_bracket)
      {
         string reference=DFloat(request.price),grid=DFloat(replay_tick);
         string sl=DTick(DSub(reference,DRead(stop_distance)),grid);
         string tp=DTick(DAdd(reference,DRead(target_distance)),grid);
         if(sl=="" || tp=="" || StringToDouble(sl)<=0 || StringToDouble(tp)<=0) return false;
         stop=StringToDouble(sl); target=StringToDouble(tp);
      }
      double pnl;
      modeled_cost=relative_bracket?volume*(commission_per_lot+
         2*slippage_points*replay_point_size/replay_tick*SymbolInfoDouble(_Symbol,SYMBOL_TRADE_TICK_VALUE)):0;
      double minimum_stop=(double)SymbolInfoInteger(_Symbol,SYMBOL_TRADE_STOPS_LEVEL)*replay_point_size;
      if((side=="BUY" && !(stop<request.price && request.price<target))
         || (side=="SELL" && !(target<request.price && request.price<stop))
         || !OrderCalcProfit(request.type,_Symbol,volume,request.price,stop,pnl)
         || pnl>=0 || -pnl+modeled_cost>budget
         || (relative_bracket && (tick.bid-stop<minimum_stop || target-tick.bid<minimum_stop
                                 || request.price+slippage_points*replay_point_size>=target))) return false;
      request.sl=stop; request.tp=target;
   }
   else request.position=(ulong)PositionGetInteger(POSITION_TICKET);
   if(!OrderCheck(request,check) || !TesterOnly() || !OrderSend(request,result)
      || result.retcode!=TRADE_RETCODE_DONE || result.deal==0 || result.order==0
      || !HistoryDealSelect(result.deal)) return false;
   double risk=0;
   if(opening)
   {
      double pnl;
      if(!OrderCalcProfit(request.type,_Symbol,HistoryDealGetDouble(result.deal,DEAL_VOLUME),
                          HistoryDealGetDouble(result.deal,DEAL_PRICE),stop,pnl)
         || pnl>=0 || -pnl+modeled_cost>budget
         || (relative_bracket && !(stop<HistoryDealGetDouble(result.deal,DEAL_PRICE)
                                  && HistoryDealGetDouble(result.deal,DEAL_PRICE)<target))) return false;
      risk=-pnl;
      if(relative_bracket)
      {
         if(!PositionSelect(_Symbol) || PositionGetDouble(POSITION_SL)!=stop || PositionGetDouble(POSITION_TP)!=target)
            return false;
         FileWrite(replay_output_handle,"BRACKET",signal.index,DoubleToString(request.price,replay_price_digits),
            DoubleToString(stop,replay_price_digits),DoubleToString(target,replay_price_digits),DoubleToString(replay_tick,replay_price_digits));
      }
   }
   FileWrite(replay_output_handle,"ACTION",signal.index,result.deal,result.order,DoubleToString(request.price,replay_price_digits),Money(risk));
   return true;
}

void OnTick()
{
   if(!TesterOnly() || failed || finished) return;
   MqlTick tick;
   if(!SymbolInfoTick(_Symbol,tick)) { failed=true; return; }
   long now=tick.time_msc-offset_ms;
   if(now<start_ms) return;
   if(!started)
   {
      if(now>=end_ms || PositionsTotal()!=0 || OrdersTotal()!=0) { failed=true; return; }
      started=true;
      if(!CaptureOnly) FileWrite(replay_output_handle,"EQUITY",start_ms,Money(AccountInfoDouble(ACCOUNT_EQUITY)));
   }
   if(now<last_tick || tick.bid<=0 || tick.ask<tick.bid) { failed=true; return; }
   last_tick=now;
   FileWrite(replay_output_handle,"TICK",now,DoubleToString(tick.bid,replay_price_digits),DoubleToString(tick.ask,replay_price_digits));
   bool triggered=false;
   while(cursor<ArraySize(schedule) && schedule[cursor].time<now)
   {
      Signal signal=schedule[cursor++];
      FileWrite(replay_output_handle,"SIGNAL",signal.index,signal.time/1000,signal.action,signal.triggered,now);
      if(!CaptureOnly && signal.triggered==1 && signal.time<end_ms)
      {
         if(triggered || now>=end_ms || now-signal.time>max_delay || !Submit(signal,tick))
         { failed=true; return; }
         triggered=true;
      }
   }
   if(continuous_replay && !boundary_recorded && now>=split_ms)
   {
      if(CaptureOnly) FileWrite(replay_output_handle,"CAPTURE_BOUNDARY","IS_BOUNDARY",now,DoubleToString(tick.bid,replay_price_digits),DoubleToString(tick.ask,replay_price_digits));
      else if(!WriteState("IS_BOUNDARY",tick,now)) { failed=true; return; }
      boundary_recorded=true;
   }
   if(now>=end_ms)
   {
      if((!continuous_replay && PositionsTotal()!=0) || OrdersTotal()!=0 || cursor!=ArraySize(schedule)) { failed=true; return; }
      if(CaptureOnly) FileWrite(replay_output_handle,"CAPTURE_BOUNDARY","WINDOW_END",now,DoubleToString(tick.bid,replay_price_digits),DoubleToString(tick.ask,replay_price_digits));
      else if(continuous_replay && !WriteState("WINDOW_END",tick,now)) { failed=true; return; }
      position_open_at_end=PositionsTotal()!=0;
      if(!CaptureOnly) FileWrite(replay_output_handle,"EQUITY",end_ms,Money(AccountInfoDouble(ACCOUNT_EQUITY)));
      finished=true;
      return;
   }
   if(!CaptureOnly) FileWrite(replay_output_handle,"EQUITY",now,Money(AccountInfoDouble(ACCOUNT_EQUITY)));
}

double OnTester()
{
   if(CaptureOnly)
   {
      if(!TesterOnly() || failed || !finished || !boundary_recorded || PositionsTotal()!=0 || OrdersTotal()!=0) return 0;
      FileWrite(replay_output_handle,"CAPTURE_COMPLETE"); FileFlush(replay_output_handle); return 0;
   }
   if(!TesterOnly() || failed || !finished ||
      !HistorySelect((datetime)((start_ms+offset_ms)/1000),continuous_replay?TimeCurrent()+1:(datetime)((end_ms+offset_ms)/1000))) return 0;
   for(int i=0;i<HistoryDealsTotal();i++)
   {
      ulong id=HistoryDealGetTicket(i);
      long stamp=HistoryDealGetInteger(id,DEAL_TIME_MSC);
      if(id==0) return 0;
      if(stamp-offset_ms<start_ms) continue;
      if(stamp-offset_ms>=end_ms)
      {
         if(continuous_replay) FileWrite(replay_output_handle,"POST_WINDOW_DEAL",id,
            HistoryDealGetInteger(id,DEAL_POSITION_ID),stamp-offset_ms,
            HistoryDealGetInteger(id,DEAL_ENTRY),HistoryDealGetInteger(id,DEAL_REASON),
            HistoryDealGetString(id,DEAL_COMMENT),Money(HistoryDealGetDouble(id,DEAL_PROFIT)));
         continue;
      }
      long type=HistoryDealGetInteger(id,DEAL_TYPE), entry=HistoryDealGetInteger(id,DEAL_ENTRY);
      long reason=HistoryDealGetInteger(id,DEAL_REASON);
      if((type!=DEAL_TYPE_BUY && type!=DEAL_TYPE_SELL) || (entry!=DEAL_ENTRY_IN && entry!=DEAL_ENTRY_OUT)
         || HistoryDealGetString(id,DEAL_SYMBOL)!=_Symbol) return 0;
      MqlTick quotes[];
      int n=CopyTicksRange(_Symbol,quotes,COPY_TICKS_ALL,(ulong)stamp,(ulong)stamp);
      if(n<1 || quotes[0].bid<=0 || quotes[0].ask<quotes[0].bid) return 0;
      for(int k=1;k<n;k++) if(quotes[k].bid!=quotes[0].bid || quotes[k].ask!=quotes[0].ask) return 0;
      FileWrite(replay_output_handle,"DEAL",id,HistoryDealGetInteger(id,DEAL_ORDER),HistoryDealGetInteger(id,DEAL_POSITION_ID),
         stamp-offset_ms,entry==DEAL_ENTRY_IN?"IN":"OUT",type==DEAL_TYPE_BUY?"BUY":"SELL",
         reason==DEAL_REASON_SL?"SL":reason==DEAL_REASON_TP?"TP":reason==DEAL_REASON_EXPERT?"RULE":"UNSUPPORTED",
         DoubleToString(HistoryDealGetDouble(id,DEAL_PRICE),replay_price_digits),DoubleToString(HistoryDealGetDouble(id,DEAL_VOLUME),8),
         DoubleToString(quotes[0].bid,replay_price_digits),DoubleToString(quotes[0].ask,replay_price_digits),
         Money(HistoryDealGetDouble(id,DEAL_PROFIT)),Money(HistoryDealGetDouble(id,DEAL_COMMISSION)),
         Money(HistoryDealGetDouble(id,DEAL_SWAP)),Money(HistoryDealGetDouble(id,DEAL_FEE)));
   }
   FileWrite(replay_output_handle,"COMPLETE"); FileFlush(replay_output_handle);
   return position_open_at_end?0:1;
}

void OnDeinit(const int reason) { if(replay_output_handle!=INVALID_HANDLE) FileClose(replay_output_handle); }
