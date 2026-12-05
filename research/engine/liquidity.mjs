// Liquidity allocation with Active Bin proportional adaptation to pool inventory ratio.
import {EPS,sum,assert,finite,price,binId} from './numeric.mjs';
import {fresh} from './market.mjs';
import {bidCap} from './risk.mjs';
function pay(s,cost){finite(cost,"cost");assert(s.wallet.y+EPS>=cost,"insufficient SOL for cost");s.wallet.y=Math.max(0,s.wallet.y-cost);s.cost+=cost}
function release(s,fraction=1){finite(fraction,"fraction",0,1);for(const b of s.bins){s.wallet.x+=b.x*fraction;s.wallet.y+=b.y*fraction;b.x*=1-fraction;b.y*=1-fraction;b.liquidity*=1-fraction}s.bins=s.bins.filter(b=>b.liquidity>EPS);s.status=s.bins.length?"OPEN":"FLAT";}
function claim(s){s.wallet.x+=s.pendingFees.x;s.wallet.y+=s.pendingFees.y;s.claimed.x+=s.pendingFees.x;s.claimed.y+=s.pendingFees.y;s.pendingFees={x:0,y:0}}
function spot(s,c,p,q,m,t){
  // Synthetic executable-depth proxy. Costs embedded in execution price, not debited twice.
  if(!m?.ref.valid||!Number.isFinite(m.exitDepth)||m.exitDepth<=0)return 0;
  let amount=Math.min(Math.abs(q),m.exitDepth/p);
  const sign=Math.sign(q),e=p*(1+sign*c.slippageBps/10000);
  amount=Math.min(amount,sign>0?s.wallet.y/e:s.wallet.x);
  if(amount<EPS)return 0;
  const d=sign*amount;s.wallet.x+=d;s.wallet.y-=d*e;s.turnover+=amount*e;
  s.fills.push({id:"spot:"+s.fills.length,t,kind:"SPOT",q:d,price:e,reference:p,feeX:0,feeY:0});return d;
}
function weights(n,shape,alpha,skew=0){
  assert(["spot","curve","bid_ask","hybrid"].includes(shape),"unknown shape");finite(alpha,"hybrid alpha",0,1);assert(Number.isFinite(skew),"invalid skew");
  const edge=Array.from({length:n},(_,i)=>.1+((i+1)/n)**2),edgeSum=sum(edge),curve=Array.from({length:n},(_,i)=>Math.exp(-3*((i+1)/n)**2));
  const raw=edge.map((v,i)=>(shape==="spot"?1/n:shape==="curve"?curve[i]:shape==="bid_ask"?v/edgeSum:alpha/n+(1-alpha)*v/edgeSum)*Math.exp(skew*(i+1)/n));
  const total=sum(raw);return raw.map(x=>x/total);
}
// Ask weights allocate nominal SOL value across ask bins (x_i proportional to w_i / p_i).
// When activeBinRatio (pool's observed Y-value share in the active bin) is supplied,
// active-bin deposit matches pool composition exactly and leftover capital flows to adjacent one-sided bins.
function snapActiveBinInteger(actX,actY,raw){
  const xRaw=BigInt(raw.xRaw),yRaw=BigInt(raw.yRaw),sx=10**Number(raw.decimalsX),sy=10**Number(raw.decimalsY);
  if(xRaw<=0n&&yRaw<=0n)return [0,0];
  if(xRaw===0n){const dy=BigInt(Math.floor(Math.max(0,actY)*sy));return [0,dy>0n?Number(dy)/sy:0];}
  if(yRaw===0n){const dx=BigInt(Math.floor(Math.max(0,actX)*sx));return [dx>0n?Number(dx)/sx:0,0];}
  const dxLim=BigInt(Math.floor(Math.max(0,actX)*sx)),dyLim=BigInt(Math.floor(Math.max(0,actY)*sy));
  if(dxLim<=0n||dyLim<=0n)return [0,0];
  let dx,dy;
  if(dxLim*yRaw<=dyLim*xRaw){dx=dxLim;dy=(dx*yRaw+xRaw/2n)/xRaw;if(dy>dyLim)dy=dyLim;}
  else{dy=dyLim;dx=(dy*xRaw+yRaw/2n)/yRaw;if(dx>dxLim)dx=dxLim;}
  const diff=dx*yRaw>=dy*xRaw?dx*yRaw-dy*xRaw:dy*xRaw-dx*yRaw,tol=xRaw>=yRaw?xRaw:yRaw;
  if(dx<=0n||dy<=0n||diff>tol)return [0,0];
  return [Number(dx)/sx,Number(dy)/sy];
}
function capBinsToPoolLiquidity(bins,poolBins,c,mid,activeBinRaw=null,blockedBins=null){
  if(!bins.length||!poolBins||!Object.keys(poolBins).length)return bins;
  const blocked=new Set(blockedBins??[]),maxRatio=Math.min(c.maxBinShare,.10);
  const capFactor=Math.min(maxRatio/Math.max(EPS,1-maxRatio),.10)*.90;
  const caps=new Map();
  for(const b of bins){const ext=poolBins[b.id];caps.set(b.id,blocked.has(b.id)||!Number.isFinite(ext)||ext<=EPS?0:ext*capFactor);}
  let excessX=0,excessY=0;const kept=[];
  for(const b of bins){
    const capVal=caps.get(b.id),nb={...b};
    if(capVal<=EPS){excessX+=nb.x;excessY+=nb.y;continue;}
    if(nb.liquidity>capVal){
      const sc=capVal/nb.liquidity;let nx=nb.x*sc,ny=nb.y*sc;
      if(nb.id===mid&&activeBinRaw)[nx,ny]=snapActiveBinInteger(nx,ny,activeBinRaw);
      excessX+=Math.max(0,nb.x-nx);excessY+=Math.max(0,nb.y-ny);
      nb.x=nx;nb.y=ny;nb.liquidity=nx*price(c,nb.id)+ny;
    }
    if(nb.liquidity>EPS)kept.push(nb);
  }
  if(excessY>EPS){
    let targets=kept.filter(b=>b.id<mid&&caps.get(b.id)-b.liquidity>EPS),rem=excessY;
    for(let k=0;k<3&&rem>EPS&&targets.length;k++){
      const hs=targets.map(b=>Math.max(0,caps.get(b.id)-b.liquidity)),tot=sum(hs);if(tot<=EPS)break;
      let used=0;targets.forEach((b,i)=>{const addY=Math.min(hs[i],rem*(hs[i]/tot));if(addY>EPS){b.y+=addY;b.liquidity+=addY;used+=addY;}});
      rem-=used;targets=targets.filter(b=>caps.get(b.id)-b.liquidity>EPS);
    }
  }
  if(excessX>EPS){
    let targets=kept.filter(b=>b.id>mid&&caps.get(b.id)-b.liquidity>EPS),rem=excessX;
    for(let k=0;k<3&&rem>EPS&&targets.length;k++){
      const hs=targets.map(b=>Math.max(0,caps.get(b.id)-b.liquidity)/price(c,b.id)),tot=sum(hs);if(tot<=EPS)break;
      let used=0;targets.forEach((b,i)=>{const addX=Math.min(hs[i],rem*(hs[i]/tot));if(addX>EPS){b.x+=addX;b.liquidity=b.x*price(c,b.id)+b.y;used+=addX;}});
      rem-=used;targets=targets.filter(b=>caps.get(b.id)-b.liquidity>EPS);
    }
  }
  return kept.filter(b=>b.liquidity>EPS).sort((a,b)=>a.id-b.id);
}
function planBins(c,p,bid,ask,spec,activeBinRatio=null,activeBinRaw=null,activeBinAllowed=true){
  const mid=binId(c,p),n=spec.width,pMid=price(c,mid);
  const wb=weights(n,spec.shape,spec.alphaBid??.5,spec.skewBid??0),wa=weights(n,spec.shape,spec.alphaAsk??.5,spec.skewAsk??0);
  const active=spec.active??0;
  const map=new Map();
  function add(id,x,y){const b=map.get(id)||{id,x:0,y:0,liquidity:0};b.x+=x;b.y+=y;b.liquidity=b.x*price(c,id)+b.y;map.set(id,b)}
  let actX=ask*active,actY=bid*active;
  if(!activeBinAllowed||active<=0){actX=0;actY=0;}
  else if(Number.isFinite(activeBinRatio)&&activeBinRatio>=0&&activeBinRatio<=1){
    const targetVal=active*(ask*pMid+bid);
    if(activeBinRatio<=EPS){actY=0;actX=Math.min(ask,targetVal/pMid);}
    else if(activeBinRatio>=1-EPS){actX=0;actY=Math.min(bid,targetVal);}
    else{
      const maxVal=Math.min(targetVal,bid/activeBinRatio,(ask*pMid)/(1-activeBinRatio));
      actY=maxVal*activeBinRatio;
      actX=(maxVal*(1-activeBinRatio))/pMid;
    }
  }
  if(active>0&&activeBinAllowed&&activeBinRaw&&(actX>0||actY>0))[actX,actY]=snapActiveBinInteger(actX,actY,activeBinRaw);
  const remBid=Math.max(0,bid-actY),remAsk=Math.max(0,ask-actX);
  const ax=wa.map((w,i)=>w/price(c,mid+1+i)),axs=sum(ax);
  for(let i=0;i<n;i++){add(mid-1-i,0,remBid*wb[i]);add(mid+1+i,remAsk*ax[i]/axs,0)}
  add(mid,actX,actY);return [...map.values()].filter(b=>b.liquidity>EPS).sort((a,b)=>a.id-b.id);
}
function deploy(s,c,p,spec){
  const mkt=s.market??{},ratio=Number.isFinite(mkt.activeBinRatio)?mkt.activeBinRatio:null;
  const activeRaw=mkt.activeBinRaw??null,activeAllowed=mkt.activeBinAllowed!==false;
  const cap=bidCap(s,c,p,planBins(c,p,1,0,spec,ratio,activeRaw,activeAllowed)),bid=Math.min(spec.bidFraction*cap,Math.max(0,s.wallet.y-c.minSolReserve)),ask=s.wallet.x*spec.askFraction;
  let bins=planBins(c,p,bid,ask,spec,ratio,activeRaw,activeAllowed);
  if(mkt.paperTargetMode===true&&s.poolBins&&Object.keys(s.poolBins).length){bins=capBinsToPoolLiquidity(bins,s.poolBins,c,binId(c,p),activeRaw,mkt.blockedBins);}
  s.wallet.y-=sum(bins.map(b=>b.y));s.wallet.x-=sum(bins.map(b=>b.x));
  for(const b of bins){const old=s.bins.find(a=>a.id===b.id);if(old){old.x+=b.x;old.y+=b.y;old.liquidity+=b.liquidity}else s.bins.push(b)}
  s.status=s.bins.length?"OPEN":"FLAT";return {bid:sum(bins.map(b=>b.y)),ask:sum(bins.map(b=>b.x))};
}
function applyAction(s,c,action,t,opts={}){
  const p=fresh(s,c,t)?s.market.ref.price:null;
  const k=action.type;
  if(k==='REPOSITION'){assert(s.bins.length>0,'REPOSITION_REQUIRES_POSITION');assert(t-s.lastActionTime>=c.cooldownSeconds,'REPOSITION_COOLDOWN');assert(s.rebalances<c.maxRebalances&&s.rebalanceTurnover+s.turnover<c.maxTurnoverSol,'REBALANCE_BUDGET');}
  assert(!['DISPOSE','REMOVE_AND_DISPOSE'].includes(k)||s.allowDispose===true,'DISPOSAL_NOT_ALLOWED');
  if(["HOLD","NO_LP"].includes(k))return {status:"NO_ACTION"};
  if(k==="FUND"||k==="WITHDRAW"){assert(p!==null,"reference required for external flows");const x=finite(action.x??0,"flow x"),y=finite(action.y??0,"flow y"),sign=k==="FUND"?1:-1;if(sign<0)assert(x<=Math.min(s.wallet.x,s.baseline.x)+EPS&&y<=Math.min(s.wallet.y,s.baseline.y)+EPS,"withdraw exceeds wallet or matched HODL inventory");s.wallet.x+=sign*x;s.wallet.y+=sign*y;s.baseline.x+=sign*x;s.baseline.y+=sign*y;s.externalFlows+=sign*(x*p+y);return {status:"CONFIRMED"}}
  assert(p!==null||["CLAIM","REMOVE","REMOVE_AND_HOLD","REDUCE"].includes(k),"reference required for "+k);
  pay(s,c.operationCostSol);
  if(opts.fail)return {status:"FAILED",reason:"SYNTHETIC_FAILURE"};
  if(k==="CLAIM"){claim(s);return {status:"CONFIRMED"}}
  if(k==="DISPOSE"){const wanted=Math.min(finite(action.quantity??s.wallet.x,"dispose quantity"),s.wallet.x),sold=-spot(s,c,p,-wanted,s.market,t);return {status:sold+EPS<wanted?"PARTIAL":"CONFIRMED",sold,remainingInventory:s.wallet.x}}
  if(k==="REDUCE"||k==="REMOVE"||k==="REMOVE_AND_HOLD"||k==="REMOVE_AND_DISPOSE"){
    const fraction=k==="REDUCE"?finite(action.fraction??.5,"reduce fraction",0,1):1;
    release(s,fraction*(opts.partial?.5:1));if(k.startsWith("REMOVE"))claim(s);
    let remaining=s.wallet.x,sold=0;
    if(k==="REMOVE_AND_DISPOSE"&&!opts.partial){const wanted=s.wallet.x;sold=-spot(s,c,p,-wanted,s.market,t);remaining=s.wallet.x}
    return {status:opts.partial||(k==="REMOVE_AND_DISPOSE"&&remaining>EPS)?"PARTIAL":"CONFIRMED",remainingInventory:remaining,sold,phases:k==="REMOVE_AND_DISPOSE"?["REMOVE",opts.partial?"DISPOSE_NOT_ATTEMPTED":"DISPOSE"]:["REMOVE"]};
  }
  assert(["OPEN","ADD","REPOSITION"].includes(k),"unsupported action "+k);
  if(k==="OPEN")assert(s.bins.length===0,"OPEN requires flat position");
  if(k==="REPOSITION"){s.rebalanceTurnover+=sum(s.bins.map(b=>b.x*p+b.y));release(s);claim(s);s.rebalances++;if(opts.partial)return {status:"PARTIAL",reason:"REMOVED_NOT_REDEPLOYED"}}
  if(action.acquireSol){const budget=Math.min(finite(action.acquireSol,"acquireSol"),Math.max(0,s.wallet.y-c.minSolReserve));spot(s,c,p,budget/(p*(1+c.slippageBps/10000)),s.market,t)}
  const spec=action.spec?{...action.spec}:null;assert(spec&&Number.isInteger(spec.width)&&spec.width>0&&spec.width<=50,"invalid plan");
  for(const key of ["bidFraction","askFraction"])finite(spec[key],key,0,1);
  for(const key of ["active","alphaBid","alphaAsk"])if(spec[key]!=null)finite(spec[key],key,0,1);
  if(opts.partial){spec.bidFraction*=.5;spec.askFraction*=.5;}const d=deploy(s,c,p,spec);if(k==="REPOSITION")s.rebalanceTurnover+=d.bid+d.ask*p;return {status:opts.partial?"PARTIAL":"CONFIRMED",...d};
}
export {pay,release,claim,spot,weights,planBins,deploy,applyAction};
