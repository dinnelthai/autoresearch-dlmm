import test from 'node:test';
import assert from 'node:assert/strict';
import {IntegerKernel as K} from '../integer.mjs';
import {quoteInfo,validQuoteOrientation} from './research-contract.mjs';
import {extractMarket} from './engine-input.mjs';
import {marketDisplay,requestFromDraft} from './terminal-core.mjs';
import {referenceProbeSizes} from './reference-math.mjs';
import {targetPoolReference,collectedPaperObservation,collectedPaperInputs} from './review-observations.mjs';
import {fixedPaperReport,mapPaperPlans} from './paper-share-core.mjs';
import {openSnapshotExperiment,advanceSnapshotExperiment,updateAdaptiveSnapshot} from './paper-snapshot-run-core.mjs';
import {paperDecisionConfig,virtualManagement} from './paper-adaptive-core.mjs';
import {paperPublic} from './paper-auto-core.mjs';
import {createPaperReport} from './paper-report-core.mjs';
import {historyRecord} from './paper-history-core.mjs';

const pool='5rCf1DM8LjKTw4YqhnoLcngyZYeNnQqztScTogYHAS6',wsol='So11111111111111111111111111111111111111112',usdc='EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v';
const Q=1n<<64n;
// On Meteora DLMM, SOL (9 dec) / USDC (6 dec) with binStep=20 at ~150.14 USDC/SOL sits at activeId = -949:
// raw_Y / raw_X = 1.002^(-949) ~= 0.150141 -> human price = 0.150141 * 10^(9 - 6) ~= 150.141 USDC/SOL.
const ACTIVE_ID=-949;
function q64ForBin(binId){
 const ratio=1.002**binId;
 return BigInt(Math.round(ratio*Number(1n<<52n)))*(1n<<12n);
}

function makeUsdcSnapshot(slot,receivedMs,feeStep=0n){
 const rawHash=String(slot%10).repeat(64);
 const identity={
  pool,mintX:wsol,mintY:usdc,vaultX:'A'.repeat(32),vaultY:'B'.repeat(32),
  slot,rawHash,sdkCommit:K.SDK_COMMIT,idlBlob:'6715f5cf19dffa8651a185ac0dd823218c6a2a75',
  activeId:ACTIVE_ID,binStep:20,orientation:'BASE_X_USDC_Y',status:'IDENTITY_CHECKED_UNVERIFIED',
  sides:[{mint:wsol,vault:'A'.repeat(32),decimals:9,vaultAmountRaw:'50000000000'},{mint:usdc,vault:'B'.repeat(32),decimals:6,vaultAmountRaw:'8000000000'}]
 };
 const lo=ACTIVE_ID-35;
 const bins=Array.from({length:70},(_,idx)=>{
  const binId=lo+idx;
  const pQ64=q64ForBin(binId);
  const amountXRaw=binId>ACTIVE_ID?'20000000000':binId===ACTIVE_ID?'5000000000':'0'; // 20 SOL per ask bin
  const amountYRaw=binId<ACTIVE_ID?'3000000000':binId===ACTIVE_ID?'750000000':'0';   // 3,000 USDC per bid bin
  return {
   binId,
   amountXRaw,
   amountYRaw,
   priceQ64Raw:String(pQ64),
   liquiditySupplyRaw:String(1000n*Q),
   feeXPerTokenRaw:String(feeStep*(Q/1000n)),
   feeYPerTokenRaw:String(feeStep*(Q/500n)),
   openOrderAmountRaw:null,
   totalProcessingOrderAmountRaw:null,
   processedOrderRemainingAmountRaw:null
  };
 });
 const binsReport={...identity,status:'BITMAP_COVERAGE_CHECKED_UNVERIFIED',coverage:{expected:1,decoded:1,missing:0,unsupported:0},arrays:[{index:0,address:'C'.repeat(32),version:2,lowerBinId:lo,upperBinId:lo+69,bins}]};
 return {
  identity,
  bins:binsReport,
  proof:{path:'data/raw/usdc-'+slot,manifestHash:'d'.repeat(64),accountsHash:rawHash,requestedAt:new Date(receivedMs-200).toISOString(),receivedAt:new Date(receivedMs).toISOString()}
 };
}

test('quote contract recognizes SOL (9) and USDC/USDT (6) while rejecting inverted or mismatched decimals',()=>{
 assert.deepEqual(quoteInfo(wsol),{symbol:'SOL',decimals:9,orientation:'MEME_X_SOL_Y'});
 assert.deepEqual(quoteInfo(usdc),{symbol:'USDC',decimals:6,orientation:'BASE_X_USDC_Y'});
 assert.equal(quoteInfo('B'.repeat(32)),null);
 assert.equal(validQuoteOrientation('BASE_X_USDC_Y',6),true);
 assert.equal(validQuoteOrientation('BASE_X_USDC_Y',9),false);
 assert.equal(validQuoteOrientation('SOL_X_MEME_Y',9),false);
});

test('SOL/USDC (decimalsX=9, decimalsY=6) runs full market extraction, probe sizing, Paper accounting, Adaptive open and reporting',()=>{
 const now=1700000100000,s1=makeUsdcSnapshot(100,now-30000,0n),s2=makeUsdcSnapshot(105,now-15000,5n),s3=makeUsdcSnapshot(110,now-1000,10n);
 const stateObj={schemaVersion:1,pool,sequence:1,decisionReady:false,streams:{market:{status:'CAPTURED_UNVERIFIED',receivedAt:now-1000,evidence:{capture:'data/raw/usdc-110',slot:110,identity:s3.identity,bins:s3.bins}}}};
 const m=extractMarket(stateObj);
 assert.equal(m.decimalsX,9);
 assert.equal(m.decimalsY,6);

 const disp=marketDisplay(m,20);
 assert.ok(Math.abs(disp.activeBinPriceSolPerMeme-150.141)<0.2);

 const probes=referenceProbeSizes(m);
 assert.equal(probes.buyRaw,'1000000'); // 1 USDC probe, not 10 USDC

 const draft={kind:'UX_DRAFT_NOT_ENGINE_REQUEST',schemaVersion:1,pool,entry:'holding',goal:'balanced',horizonSeconds:1800,capitalScope:'USER_DECLARED_ALLOCATION',allowDispose:false,solHuman:'500',memeHuman:'3',riskConfig:{maxInventoryRatio:.65,maxInventoryTokens:100,minSolReserve:25,maxLossSol:200,stressDrop:.4,maxBinShare:.1,operationCostSol:.25,feeBps:40,protocolShare:.05,slippageBps:30}};
 const req=requestFromDraft(draft,m);
 assert.equal(req.solRaw,'500000000');   // 500 USDC in 10^6 raw units
 assert.equal(req.memeRaw,'3000000000'); // 3 SOL in 10^9 raw units

 const tref=targetPoolReference(m,now);
 assert.ok(Math.abs(tref.price-150.141)<0.2);
 assert.ok(tref.depth>=3000); // >= 3,000 USDC contiguous depth

 // Fixed & Adaptive Paper lifecycle on 6-decimal USDC quote
 const budget={solRaw:req.solRaw,memeRaw:req.memeRaw,allowDispose:false,minSolReserve:25,operationCostSol:.25,maxBinShare:.1};
 const fixed=fixedPaperReport({snapshot:s1,budget});
 assert.equal(fixed.market.decimalsY,6);
 const mapped=mapPaperPlans({snapshot:s1,report:fixed,budget});
 assert.equal(mapped.status,'PAPER_SHARE_DIAGNOSTIC_UNVERIFIED');

 const backendHash='f'.repeat(64);
 const policy={maxDrawdownBps:2500,maxGapSeconds:120,maxLossSolRaw:'200000000',exitCostSolRaw:'250000'};
 let exp=openSnapshotExperiment({id:'auto-usdc-1',snapshot:s1,report:fixed,budget,policy,backendHash,frozenAt:now-29000,adaptiveOnly:true});
 assert.equal(exp.decimalsX,9);
 assert.equal(exp.decimalsY,6);
 // 3 SOL * 150 USDC/SOL + 500 USDC = 950 USDC = 950,000,000 micro-USDC (within 1 micro-USDC Q64 floor)
 assert.ok(BigInt(exp.rows[0].initialNavYRaw)>=950000000n&&BigInt(exp.rows[0].initialNavYRaw)<=951000000n);

 const decCfg=paperDecisionConfig(req.riskConfig,{cooldownSeconds:60,maxRebalances:8,maxTurnoverSol:2500},{},exp.policy,exp.decimalsY);
 assert.equal(decCfg.maxLossSol,200);
 exp.adaptiveRequest={...req,riskConfig:decCfg};

 // Advance across s2 and s3 with active USDC swap volume
 const hist={status:'CAPTURED_UNVERIFIED',receivedAt:now-31000,evidence:{decoded:{pool,position:null,status:'EVENTS_DECODED_UNVERIFIED',gaps:[],transactions:[{signature:'t1',success:true,slot:98,blockTime:Math.floor(now/1000)-45},{signature:'t2',success:true,slot:99,blockTime:Math.floor(now/1000)-35}],events:[{pool,id:'t1:0',signature:'t1',slot:98,blockTime:Math.floor(now/1000)-45,swapForY:false,direction:'Y_TO_X',amountInRaw:'25000000000',amountOutRaw:'166000000000'},{pool,id:'t2:0',signature:'t2',slot:99,blockTime:Math.floor(now/1000)-35,swapForY:true,direction:'X_TO_Y',amountInRaw:'160000000000',amountOutRaw:'24000000000'}]}}};
 const obs1=collectedPaperObservation({m:{...m,slot:100,rawHash:s1.identity.rawHash,receivedAt:now-30000},history:hist,now:now-30000});
 const obs2=collectedPaperObservation({m:{...m,slot:105,rawHash:s2.identity.rawHash,receivedAt:now-15000},history:hist,now:now-15000});
 const obs3=collectedPaperObservation({m,history:hist,now});
 assert.equal(obs3.event.flowSol,49000); // 49,000 USDC volume scaled by 10^6, not 0.049 SOL!

 const rec1=historyRecord(exp,null);
 exp=advanceSnapshotExperiment(exp,{previous:s1,snapshot:s2,backendHash,now:now-14000});
 const reviewed2=collectedPaperInputs({m:{...m,slot:105,rawHash:s2.identity.rawHash},req:exp.adaptiveRequest,samples:[obs1,obs2],asOf:Math.floor((now-14000)/1000)});
 const preview2=virtualManagement({state:exp,row:exp.rows[1],snapshot:s2,reviewed:reviewed2});
 assert.equal(preview2.selected.action.type,'OPEN');
 exp=updateAdaptiveSnapshot(exp,{snapshot:s2,reviewed:reviewed2,preview:preview2,reviewHash:'e'.repeat(64),now:now-14000});
 assert.equal(exp.rows[1].pendingAdaptive.action,'OPEN');
 const rec2=historyRecord(exp,rec1.recordHash);

 exp=advanceSnapshotExperiment(exp,{previous:s2,snapshot:s3,backendHash,now});
 const reviewed3=collectedPaperInputs({m,req:exp.adaptiveRequest,samples:[obs1,obs2,obs3],asOf:Math.floor(now/1000)});
 const preview3=virtualManagement({state:exp,row:exp.rows[1],snapshot:s3,reviewed:reviewed3});
 exp=updateAdaptiveSnapshot(exp,{snapshot:s3,reviewed:reviewed3,preview:preview3,reviewHash:'e'.repeat(64),now});
 assert.equal(exp.rows[1].status,'OPEN_PROXY');
 const rec3=historyRecord(exp,rec2.recordHash);

 const pub=paperPublic(exp,{status:'UPDATED_UNVERIFIED',running:true},{now,maxAgeMs:120000});
 assert.equal(pub.decimalsY,6);

 const repBuilder=createPaperReport(exp);
 repBuilder.add(rec1);repBuilder.add(rec2);repBuilder.add(rec3);
 const rep=repBuilder.finish();
 assert.equal(rep.decimalsY,6);
});
