"""No live or historical data is generated; exercise publication with temporary fixtures."""
import copy
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from prediction_engine import engine
import research_delivery
from stock_prediction_evidence import load_catalog

class PublicIndexOverflowCandidate(unittest.TestCase):
    def contract(self, batch="fixture-batch"):
        return {
            "schema_version": engine.SCHEMA_VERSION,
            "contract_version": engine.REPORT_VERSION,
            "updated_at": batch,
            "forward_outcome_ledger": {"updated_at": batch, "markets": {"TW": {"records": "測試" * 25_000}}},
            "factor_discovery": {"detail": "x" * 120_000},
            "learning": {"detail": "y" * 45_000},
            "paper_portfolios": {"recent": [{"symbol":"FIXTURE","weight":1.0}]},
            "policy": {"formal_v6_unchanged": True, "automatic_orders": False},
            "symbols": {"TW:FIXTURE": {
                "symbol":"FIXTURE", "name":"fixture", "market":"TW", "asset_group":"TW_STOCK",
                "session_date":"2026-01-02", "horizons":{"NEXT_1D":{"expected_return_pct":1.23}}
            }},
            "rankings": {"TW_STOCK":{"NEXT_1D":[{"symbol":"FIXTURE","rank":1}]}},
        }

    def test_index_guard_stays_and_external_ledger_verified_without_changing_source(self):
        with tempfile.TemporaryDirectory() as temp:
            reports=Path(temp)
            contract=self.contract()
            before=copy.deepcopy(contract)
            legacy={k:v for k,v in contract.items() if k not in ("symbols","rankings")}
            self.assertGreater(engine._json_size(legacy), engine.MAX_PUBLIC_INDEX_BYTES)
            ledger=reports/"forward_outcome_ledger.json"
            engine._write_json(ledger, contract["forward_outcome_ledger"],compact=False)
            original=ledger.read_bytes()
            index, health=engine._write_chunked_contract(reports,contract)
            self.assertEqual(contract,before)
            self.assertLess(health["index_bytes"],300_000)
            self.assertEqual(engine.MAX_PUBLIC_INDEX_BYTES,300_000)
            ref=index["forward_outcome_ledger"]
            self.assertEqual(ref["path"],ledger.name)
            self.assertEqual(ref["updated_at"],contract["updated_at"])
            self.assertFalse(ref["complete_payload_inline"])
            self.assertEqual(ref["bytes"],len(original))
            self.assertEqual(ref["sha256"],hashlib.sha256(original).hexdigest())
            self.assertEqual(ledger.read_bytes(),original)
            self.assertEqual(json.loads(original),contract["forward_outcome_ledger"])
            for key in ("factor_discovery","learning","paper_portfolios","policy"):
                self.assertEqual(index[key],contract[key])
            chunk=json.loads((reports/index["data_files"]["TW_STOCK"]["NEXT_1D"]).read_bytes())
            self.assertEqual(chunk["predictions"][0]["expected_return_pct"],1.23)
            self.assertEqual(chunk["rankings"],contract["rankings"]["TW_STOCK"]["NEXT_1D"])
            print("legacy fixture bytes:",engine._json_size(legacy),"external candidate index:",health["index_bytes"],"ledger bytes:",len(original))

    def test_research_delivery_reader_keeps_exact_census_for_new_index_shape(self):
        with tempfile.TemporaryDirectory() as temp:
            reports=Path(temp)
            batch="2026-01-02 20:00:00"
            c=self.contract(batch)
            row=c["symbols"]["TW:FIXTURE"]
            records={code:{"session_date":"2026-01-02","model_version":"fixture",
                           "created_at":batch,"expected_return_pct":1.23}
                     for code in engine.HORIZONS}
            row["horizons"]=records
            engine._write_json(reports/"forward_outcome_ledger.json",c["forward_outcome_ledger"],compact=False)
            engine._write_chunked_contract(reports,c)
            catalog=load_catalog(reports)
            self.assertEqual(catalog["issues"],[])
            self.assertEqual(len(catalog["records"]),len(engine.HORIZONS))
            judgment={k:{} for k in research_delivery.JUDGMENT_FIELDS}
            judgment.update(mode="test",evaluated_at=batch,source_session_date="2026-01-02",
                            headline="Synthetic only",execution_authorized=False,holdings_assumed=False,
                            probability=None,target_price=None)
            judgment["short"]["forecast_basis"]=[]
            judgment["quarter"]["learning_status"]={}
            analysis={"updated_at":batch,"analyzed_count":1,
                      "research_integration":{"status":"complete_projection","sources":catalog["sources"]},
                      "data":[{"market":"TW","symbol":"FIXTURE","name":"fixture","research":{
                           "judgment":judgment,
                           "horizons":[{"status":"frozen_research","horizon_code":code,**rec}
                                       for code,rec in records.items()]}}]}
            engine._write_json(reports/"all_analysis.json",analysis)
            # This pure builder only returns ephemeral bytes, no production writes.
            output=research_delivery.build_delivery(reports)
            index=json.loads(output[research_delivery.INDEX])
            self.assertEqual(index["status"],"complete")
            self.assertEqual(index["identity_count"],1)
            self.assertEqual(index["horizon_count"],len(engine.HORIZONS))
            self.assertFalse(index["reader_contract"]["execution_authorized"])
            self.assertFalse((reports/research_delivery.INDEX).exists())

    def test_missing_ledger_does_not_create_index_or_chunks(self):
        with tempfile.TemporaryDirectory() as temp:
            reports=Path(temp)
            with self.assertRaises(FileNotFoundError):
                engine._write_chunked_contract(reports,self.contract())
            self.assertFalse((reports/"prediction_engine.json").exists())
            self.assertEqual(list(reports.glob("prediction_engine_data_*.json")),[])

    def test_different_ledger_bytes_or_batch_do_not_publish(self):
        with tempfile.TemporaryDirectory() as temp:
            reports=Path(temp)
            c=self.contract()
            bad=copy.deepcopy(c["forward_outcome_ledger"]);bad["markets"]={}
            engine._write_json(reports/"forward_outcome_ledger.json",bad,compact=False)
            with self.assertRaisesRegex(RuntimeError,"content mismatch"):
                engine._write_chunked_contract(reports,c)
            c["forward_outcome_ledger"]["updated_at"]="wrong-batch"
            with self.assertRaisesRegex(RuntimeError,"batch mismatch"):
                engine._write_chunked_contract(reports,c)
            self.assertFalse((reports/"prediction_engine.json").exists())

    def test_oversized_remaining_fields_fail_closed(self):
        with tempfile.TemporaryDirectory() as temp:
            reports=Path(temp)
            c=self.contract()
            c["factor_discovery"]["detail"]="x"*301_000
            engine._write_json(reports/"forward_outcome_ledger.json",c["forward_outcome_ledger"],compact=False)
            with self.assertRaisesRegex(RuntimeError,"index exceeded 300000"):
                engine._write_chunked_contract(reports,c)
            self.assertFalse((reports/"prediction_engine.json").exists())

if __name__=="__main__":
    unittest.main(verbosity=2)
