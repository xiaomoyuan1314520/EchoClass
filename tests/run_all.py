"""汇总运行契约、SDK、卡片分片/规范化、真模型规则回归、检索、Anki、观测、服务、schema、TS 类型、校验器回归、ASR、调度与端到端冒烟测试。

运行： python tests/run_all.py
"""
from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import test_anki  # noqa: E402
import test_asr  # noqa: E402
import test_asr_server  # noqa: E402
import test_card_normalization  # noqa: E402
import test_cards_sharded  # noqa: E402
import test_client_sdk  # noqa: E402
import test_contracts  # noqa: E402
import test_correction  # noqa: E402
import test_deadlines  # noqa: E402
import test_e2e_smoke  # noqa: E402
import test_error_warn_coverage  # noqa: E402
import test_lan_mobile  # noqa: E402
import test_live_rules  # noqa: E402
import test_metrics  # noqa: E402
import test_mindmap  # noqa: E402
import test_privacy  # noqa: E402
import test_retrieval  # noqa: E402
import test_scheduler  # noqa: E402
import test_schemas  # noqa: E402
import test_service  # noqa: E402
import test_settings_api  # noqa: E402
import test_store  # noqa: E402
import test_types  # noqa: E402
import test_validator_regressions  # noqa: E402
import test_web  # noqa: E402


def main() -> int:
    failures = (test_contracts.main() + test_client_sdk.main()
                + test_card_normalization.main() + test_cards_sharded.main()
                + test_correction.main()
                + test_live_rules.main() + test_retrieval.main()
                + test_anki.main() + test_metrics.main() + test_mindmap.main() + test_privacy.main()
                + test_deadlines.main()
                + test_service.main() + test_settings_api.main() + test_store.main() + test_schemas.main()
                + test_validator_regressions.main() + test_types.main()
                + test_asr.main() + test_asr_server.main() + test_scheduler.main()
                + test_error_warn_coverage.main()
                + test_lan_mobile.main()
                + test_web.main()
                + test_e2e_smoke.main())
    status = "全部通过" if failures == 0 else f"{failures} 个套件失败"
    print(f"\nrun_all: {status}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
