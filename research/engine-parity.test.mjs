// Engine determinism, accounting conservation, and facade parity tests across synthetic fixtures.
import test from 'node:test';
import assert from 'node:assert/strict';
import {Engine,createResearchEngine} from './engine.mjs';
import {engineSourcePaths} from './engine-source-paths.mjs';
import {readFile,readdir} from 'node:fs/promises';
const requests=[{"entry":"holding","meme":50000,"sol":5,"initialPrice":0.0001},{"entry":"sol","meme":0,"sol":10,"initialPrice":0.0001},{"entry":"position","meme":1000,"sol":5,"initialPrice":0.0001,"positionBins":[{"id":-1,"x":0,"y":1},{"id":1,"x":5000,"y":0}],"pendingFeeX":1,"pendingFeeY":0.001}];
const kinds=['range','up','down','crash'];
for(const kind of kinds){
 for(const req of requests){
  test('engine determinism and accounting conservation '+kind+' '+req.entry,()=>{
   const cfg={executionDelaySeconds:0,forecastSteps:4};
   const first=Engine.compare(structuredClone(req),Engine.demo(kind),cfg);
   const second=Engine.compare(structuredClone(req),Engine.demo(kind),cfg);
   assert.deepStrictEqual(first,second);
   assert.equal(JSON.stringify(first),JSON.stringify(second));
   assert.equal(first.results.length,7);
   for(const run of first.runs){
    assert.ok(Number.isFinite(run.report.nav)&&run.report.nav>=0);
    assert.ok(Math.abs(run.report.residual)<1e-8,'accounting residual must vanish: '+run.report.residual);
   }
  });
 }
}
test('facade shape and source inventory',async()=>{const a=createResearchEngine(),b=createResearchEngine();assert.notEqual(a,b);assert.deepEqual(Object.keys(a),["DEFAULTS","config","requestConfig","candidatePlans","selectByUtility","compareWithHold","price","binId","cvar","newState","balances","nav","hodl","reportAt","reference","classify","marketAdmission","referenceUncertainty","risk","exitExposure","bidCap","weights","planBins","applyAction","swap","event","submit","executePending","forecast","evaluate","decide","liquidation","run","compare","demo","opportunities","createSession","analyzeRequest","evaluateSamples","scenarioSuite","optimizeSamples"]);assert.ok(Object.isFrozen(a.DEFAULTS));const files=(await readdir(new URL('./engine/',import.meta.url))).filter(x=>x.endsWith('.mjs')).sort();assert.deepEqual(engineSourcePaths.filter(x=>x.startsWith('research/engine/')).map(x=>x.split('/').at(-1)).sort(),files);for(const p of engineSourcePaths)assert.ok((await readFile(new URL('../'+p,import.meta.url))).length)});
