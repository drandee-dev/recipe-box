"""Canonical inputs for the AI structurer, run against a deployed API.

The prompt in app/ai.py has now regressed twice in ways nothing would catch: a
hashtag block quietly halved the parse rate, and a tightening written for images
taught the model to reject any caption that lists ingredients without a method —
which is most of them, because the method is in the video. Both looked fine in
code review and both only showed up when a real post came back as a link card.

This is the cheap version of a test suite for that: a handful of captions whose
answers are not in doubt, run against the live endpoint. It costs a few model
calls, so run it after touching SYSTEM, not on every commit.

    python backend/scripts/prompt_check.py
    python backend/scripts/prompt_check.py --api http://localhost:8002 --runs 3
"""

import argparse
import json
import re
import urllib.error
import urllib.request

DEFAULT_API = "https://recipe-box-api-sage.vercel.app"

# Each case: the text, and what has to be true of the answer. `recipe` False
# means the endpoint is expected to reject it as not a recipe.
CASES = [
    {
        "name": "ingredients only, no method",
        "why": "the common social caption — the method is in the video",
        "text": (
            "Green onion crispy mayo chicken under 25 mins series:\n\n"
            "Ingredients:\n3/4 kg chicken\nSalt\n1 tbsp garlic\n2 tbsp soy sauce\n"
            "1 tbsp oyster sauce\n2 tbsp mayo 3 tbsp cornstarch"
        ),
        "recipe": True,
        "min_ingredients": 5,
        "max_steps": 0,
        # It literally says "Ingredients:", which is a label and not a part.
        "no_sections": True,
    },
    # The made-up steps cases (2026-12-14). A list of ingredients is not a method,
    # and on 2026-11-30 the model added "season the chicken" or "drizzle with oil"
    # to 3 of 7 answers. "Seasonings used" still does not state a step (Andre's rule).
    {
        "name": "seasonings list and an air fryer time",
        "why": "post #9: the only method is the time and temperature, so exactly one step",
        "text": (
            "easy air fryer chicken | simple recipe and minimal cooking steps (:  "
            "serving size: 1 chicken breast seasonings used:  salt pepper onion/garlic "
            "powder thyme paprika parsley lemon juice  1 teaspoon olive oil  air fry at "
            "375F for 18-20 minutes  #creatorsearchinsights #easyrecipe #airfryerchicken "
            "#airfryerrecipes #healthycooking #chickenrecipe #highprotein"
        ),
        "recipe": True,
        "min_ingredients": 6,
        "min_steps": 1,
        "max_steps": 1,
    },
    {
        "name": "ingredients and an oven time only",
        "why": "a bare time and temperature is one step, not a method to fill in",
        "text": (
            "Crispy garlic parmesan broccoli, my favourite side\n\nIngredients\n"
            "1 large head broccoli, cut into florets\n2 tbsp olive oil\n"
            "3 cloves garlic, minced\n1/2 tsp salt\n1/4 tsp chili flakes\n"
            "2 tbsp grated parmesan\n\n425F for 20 minutes in the oven"
        ),
        "recipe": True,
        "min_ingredients": 6,
        "min_steps": 1,
        "max_steps": 1,
    },
    {
        "name": "full numbered method",
        "why": "the control: the step rule must never drop a step that is written",
        "text": (
            "One pan lemon chicken and rice\n\n4 chicken thighs\n1 tsp salt\n"
            "1 tbsp olive oil\n1 small onion, diced\n1 cup rice\n2 cups chicken stock\n"
            "1 lemon\n\n1. Rub the salt over the chicken.\n2. Heat the oil in a wide pan "
            "and brown the chicken for 5 minutes per side, then take it out.\n"
            "3. Cook the onion in the same pan for 3 minutes.\n4. Stir in the rice and "
            "stock.\n5. Put the chicken back on top, cover and simmer for 18 minutes.\n"
            "6. Squeeze the lemon over it and serve."
        ),
        "recipe": True,
        "min_ingredients": 7,
        "min_steps": 6,
    },
    {
        "name": "ingredients and method",
        "why": "the easy case; a failure here means something is badly wrong",
        "text": (
            "Lemon garlic salmon\n\n2 salmon fillets\n1 lemon\n3 cloves garlic\n"
            "2 tbsp butter\n\nSear the salmon skin down for 4 minutes, flip, add the "
            "butter and garlic, and spoon it over for another 2."
        ),
        "recipe": True,
        "min_ingredients": 4,
        "min_steps": 1,
    },
    {
        "name": "hashtag block on the end",
        "why": "hashtags read as social-post furniture and once cost 2 parses in 5",
        "text": (
            "Best banana bread ever!!\n\n3 ripe bananas\n200 g flour\n100 g sugar\n"
            "2 eggs\n\nMash, mix, bake at 180C for 45 minutes.\n\n"
            "#bananabread #baking #easyrecipes #food #yummy #dessert #homemade"
        ),
        "recipe": True,
        "min_ingredients": 4,
        "min_steps": 1,
        "no_sections": True,
    },
    {
        "name": "named parts, butter three times",
        "why": "the case sections exist for: the same ingredient under three headings, "
        "and steps that say 'the melted butter' without saying which",
        "text": (
            "Apple Crumble Cheesecake Bars\n\nIngredients\n\nFor the Crust\n"
            "2 1/2 cups graham cracker crumbs\n4 tablespoons sugar\n"
            "8 tablespoons unsalted butter, melted\n\nFor the Crumble Topping\n"
            "1 cup all-purpose flour\n1 cup brown sugar\n"
            "8 tablespoons unsalted butter, melted\n\nFor the Apples\n"
            "4 tablespoons unsalted butter\n4 large apples, peeled and diced\n"
            "1/3 cup brown sugar\n\nDirections\n\nFor Crust\n"
            "Mix the crumbs, sugar and the melted butter. Press into the pan and bake "
            "10 minutes.\n\nFor the Apples\nMelt the butter in a skillet, add the apples "
            "and sugar and cook 4 minutes.\n\nFor the Topping\nWhisk the flour and "
            "sugar, then pour in the melted butter and toss until clumpy.\n\n"
            "Assemble\nTop the crust with the apples and the crumble and bake 45 minutes."
        ),
        "recipe": True,
        "min_ingredients": 8,
        "min_steps": 3,
        "sections": True,
    },
    {
        "name": "Spanish, metric",
        "why": "Haiku 5.5 kept the Spanish in brackets on every ingredient and added °F and inches",
        "text": (
            "Pollo al horno con papas\n\nIngredientes\n1 kg de muslos de pollo\n"
            "600 g de papas en rodajas\n4 dientes de ajo picados\n"
            "3 cucharadas de aceite de oliva\n1 cucharadita de pimentón\n\nPreparación\n"
            "Mezcla todo en una fuente de 30 cm.\n"
            "Hornea 50 minutos a 200 °C, hasta que el pollo esté dorado."
        ),
        "recipe": True,
        "min_ingredients": 5,
        "min_steps": 2,
        # `kept` is compared in lower case with the spaces taken out. `absent` is
        # patterns with the spaces left in, so "pinch" and "virgin)" don't match.
        "kept": ["200°c", "30cm"],
        "absent": [r"\bpollo\b", r"\bpapas\b", r"\bajo\b", r"\baceite\b", r"\bpimentón\b",
                   r"°\s*f\b", r"\binch(es)?\b", r"\bin\)"],
    },
    {
        "name": "not a recipe",
        "why": "the guard has to still hold, or every link becomes a fake recipe",
        "text": (
            "Went back to that little place near the harbour tonight and it was even "
            "better than last time. The room was packed by eight and the service never "
            "slipped once. Bring cash, they still don't take cards."
        ),
        "recipe": False,
    },
]


def structure(api: str, text: str) -> dict | None:
    """The recipe dict, or None when the endpoint says it isn't a recipe."""
    request = urllib.request.Request(
        f"{api.rstrip('/')}/api/recipes/structure",
        data=json.dumps({"text": text}).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        if exc.code == 422:
            return None
        raise SystemExit(f"HTTP {exc.code} from {api}: {exc.read().decode()[:200]}")


def check(case: dict, result: dict | None) -> tuple[bool, str]:
    if not case["recipe"]:
        return (result is None, "read as a recipe when it isn't one" if result else "rejected")
    if result is None:
        return False, "rejected as not a recipe"

    ingredients = len(result.get("ingredients") or [])
    steps = len(result.get("instructions") or [])
    if ingredients < case.get("min_ingredients", 1):
        return False, f"{ingredients} ingredients, wanted {case['min_ingredients']}+"
    if steps < case.get("min_steps", 0):
        return False, f"{steps} steps, wanted {case['min_steps']}+"
    if "max_steps" in case and steps > case["max_steps"]:
        # More steps than the text gives means some were made up.
        made = result.get("instructions")
        return False, f"{steps} steps, wanted at most {case['max_steps']}: {made}"

    lines = [i["raw"] for i in result.get("ingredients") or []] + (result.get("instructions") or [])
    written = "\n".join(lines).lower()
    lost = [w for w in case.get("kept", []) if w not in written.replace(" ", "")]
    extra = [p for p in case.get("absent", []) if re.search(p, written)]
    if lost or extra:
        return False, f"missing {lost}, should not be there {extra}"

    named = {i.get("group") for i in result.get("ingredients") or [] if i.get("group")}
    step_groups = result.get("instruction_groups")
    if case.get("no_sections") and (named or step_groups):
        # A source that never divided itself must not come back divided.
        return False, f"invented sections: {sorted(named)} / {step_groups}"
    if case.get("sections"):
        if len(named) < 3:
            return False, f"{len(named)} ingredient sections, wanted 3: {sorted(named)}"
        butter = {i.get("group") for i in result["ingredients"] if "butter" in i["raw"].lower() and "graham" not in i["raw"].lower()}
        if len(butter - {None}) < 3:
            return False, f"the three butters sit under {sorted(g for g in butter if g)}"
        if not step_groups or len(step_groups) != steps or len({g for g in step_groups if g}) < 2:
            return False, f"step sections missing or misaligned: {step_groups}"
    return True, f"{ingredients} ingredients, {steps} steps" + (
        f", sections {sorted(named)}" if named else ""
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--api", default=DEFAULT_API)
    # The model is not deterministic. One pass says the prompt is not obviously
    # broken; three says something about how reliably it holds.
    parser.add_argument("--runs", type=int, default=1)
    args = parser.parse_args()

    print(f"{args.api}  ({args.runs} run{'s' if args.runs > 1 else ''})\n")
    failures = 0
    for case in CASES:
        outcomes = []
        for _ in range(args.runs):
            ok, detail = check(case, structure(args.api, case["text"]))
            outcomes.append((ok, detail))
        passed = sum(1 for ok, _ in outcomes if ok)
        if passed < args.runs:
            failures += 1
        mark = "ok  " if passed == args.runs else "FAIL"
        print(f"{mark} {case['name']}: {passed}/{args.runs} — {outcomes[-1][1]}")
        print(f"     {case['why']}")

    print(f"\n{len(CASES) - failures}/{len(CASES)} cases clean")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
