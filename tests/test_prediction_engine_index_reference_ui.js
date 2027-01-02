const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const path = require('node:path');
const root = path.resolve(__dirname, '..');
const renderer = fs.readFileSync(path.join(root, 'prediction_engine.js'), 'utf8');
const home = fs.readFileSync(path.join(root, 'index.html'), 'utf8');

// The existing main-page ledger reader continues to load the standalone artifact.
assert.match(home, /fetchJSON\('reports\/forward_outcome_ledger\.json'\)/);

const updated = '2026-01-02 20:00:00';
const group = 'TW_STOCK', horizon = 'NEXT_1D';
const item = {name:'Synthetic only',symbol:'FIXTURE',rank:1,expected_return_pct:1.23,
  target_side:'UP',probability_pct:51,model_version:'fixture',trade_blocked:true};
const chunk = 'prediction_engine_data_fixture.json';
const common = {updated_at:updated,run_summary:{symbol_count:1,current_universe_count:1,latest_prediction_count:10},
  database:{matured_predictions:0,capacity_pct:1.25},
  market_status:{TW:{session_date:'2026-01-02'}},
  data_files:{[group]:{[horizon]:{parts:[chunk]}}},
  factor_discovery:{groups:{[group]:{[horizon]:{status:'preliminary_associations_ready',session_count:20,
    sample_count:100,rising_associations:[{label:'Fixture factor',high_minus_low_return_pct:2,high_positive_rate_pct:60,high_sample_count:20}]}}}},
  paper_portfolios:{recent:[{market:'TW',horizon_code:horizon,status:'open',currency:'TWD',capital:100,
    positions:[{symbol:'FIXTURE',rank:1,weight:1}]}]}};

async function run(ledger) {
  const elements = new Map(), requested = [];
  const manifest = {...common,forward_outcome_ledger:ledger};
  const sandbox = {window:{location:{search:''}}, URLSearchParams,
    document:{querySelectorAll:()=>[],getElementById:(id)=>{
      if(!elements.has(id)) elements.set(id,{});
      return elements.get(id);
    }},
    fetch:async (url)=>{
      const name=url.split('?')[0];
      requested.push(name);
      const data=name==='reports/prediction_engine.json'?manifest:
        name==='reports/'+chunk?{rankings:[item]}:null;
      assert(data,'unexpected request: '+name);
      return {ok:true,json:async()=>data};
    }};
  vm.runInNewContext(renderer,sandbox);
  await new Promise(resolve=>setImmediate(resolve));
  assert.deepEqual(requested,['reports/prediction_engine.json','reports/'+chunk]);
  assert.match(elements.get('status').textContent,/2026-01-02/);
  assert.match(elements.get('summary').innerHTML,/十週期答案/);
  assert.match(elements.get('candidates').innerHTML,/Synthetic only/);
  assert.match(elements.get('candidates').innerHTML,/交易限制：阻擋/);
  assert.match(elements.get('factorInsights').innerHTML,/Fixture factor/);
  assert.match(elements.get('portfolios').innerHTML,/FIXTURE/);
  return Object.fromEntries(elements);
}
(async()=>{
  const legacy=await run({updated_at:updated,markets:{}});
  const external=await run({format:'external_json_v1',path:'forward_outcome_ledger.json',
    sha256:'0'.repeat(64),bytes:123,updated_at:updated,complete_payload_inline:false});
  assert.deepEqual(external,legacy);
  console.log('Legacy and external index: identical live renderer output; two fixture fetches each; standalone homepage ledger reader preserved.');
})().catch(e=>{console.error(e);process.exitCode=1;});
