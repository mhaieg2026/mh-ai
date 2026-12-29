"""نفس السؤال على الشخصيات، بموديل حقيقي — عشان تشوف الفرق بعينك.

    python3 scripts/persona_check.py
    python3 scripts/persona_check.py "أبدأ مشروع صغير إزاي؟"
    AI_PROVIDER=pollinations python3 scripts/persona_check.py   # من غير مفتاح

الاختبارات الآلية (`tests/test_personas.py`) بتتأكد إن برومبت كل شخصية بيوصل
للموديل. السكربت ده بيسأل الموديل نفسه ويطبع الردود جنب بعض، ومعاها توقيع
الأسلوب: طول الرد، وأول كلمة، وهل فيه خطوات مرقّمة. لازم مزوّد شغال: مفتاح في
البيئة، أو pollinations المجاني (رد كل ٤٥ ثانية، فالسكربت بينتظر بينهم).
"""

from __future__ import annotations

import asyncio
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.ai import AIError, active_provider, generate_reply  # noqa: E402
from app.personas import PERSONAS, system_prompt  # noqa: E402

QUESTION = "أبدأ مشروع صغير إزاي؟ وأبدأ بإيه بالظبط؟"
PICK = ("friend", "advisor", "manager", "coach")


def style_signature(reply: str) -> str:
    """علامات ظاهرة بتفرّق الأسلوب: الطول، الافتتاح، الخطوات، الإلحاح."""
    lines = [line for line in reply.splitlines() if line.strip()]
    numbered = len(re.findall(r"^\s*[١٢٣1-9][\)\.\-]", reply, re.M))
    bullets = len(re.findall(r"^\s*[-•]\s+", reply, re.M))
    first = lines[0].strip() if lines else ""
    urgent = sum(reply.count(word) for word in ("يلا", "دلوقتي", "بينا", "امشي"))
    return (
        f"{len(reply)} حرف، {len(lines)} سطر، أول كلمة: «{first[:22]}»، "
        f"خطوات مرقّمة: {numbered}، نقاط: {bullets}، كلمات إلحاح: {urgent}"
    )


async def main() -> int:
    question = " ".join(sys.argv[1:]).strip() or QUESTION
    print(f"المزوّد: {active_provider()}")
    print(f"السؤال: {question}\n")

    failed = 0
    for index, persona_id in enumerate(PICK):
        persona = next(p for p in PERSONAS if p.id == persona_id)
        if index:
            # pollinations المجاني: رد كل ٤٥ ثانية، فبنستنى بدل ما ناكل الحد.
            await asyncio.sleep(46 if active_provider() == "pollinations" else 3)
        try:
            reply, provider = await generate_reply(
                question, None, system=system_prompt(persona_id)
            )
        except AIError as exc:
            failed += 1
            print(f"— {persona.name} ({persona_id}): فشل — {exc}\n")
            continue
        print(f"— {persona.name} ({persona_id}) عبر {provider}")
        print(f"  [{style_signature(reply)}]")
        print("  " + reply.strip().replace("\n", "\n  "))
        print()

    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
