"""Topics the app suggests for ages 7 to 9 (MAKE-8), so that lessons cover more than sums and spelling.

A fixed list written by hand, not by an LLM: the parent sees the same ideas every time, and nothing about the child is
used or sent. In each area the topics are in the order in which to learn them. `skills` are the built-in ones that
belong to an area. Each topic is general knowledge; nothing here comes from a family (this repository is public).
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class Area:
    name: str
    why: str
    away: str                             # what a video cannot give: something to do together
    topics: tuple[tuple[str, str], ...]   # (topic, what it should teach)
    skills: tuple[str, ...] = ()


AREAS = (
    Area("Numbers", "Sums, money and time in daily life", "Let your child pay for something small and count the change.", (
        ("Skip counting to times tables", "Count in 2s, 5s and 10s. Equal groups. 3 groups of 5 is 3 × 5 = 15."),
        ("Sharing equally", "Dividing as sharing into equal groups, only with no remainder. Link it to times tables."),
        ("Halves and quarters", "Equal parts of one whole, told with things that are shared equally, not with drawings of shapes. Two halves and four quarters make one whole. Parts that are not equal are not halves."),
        ("Hours and minutes", "60 minutes make an hour and 24 hours make a day. Morning and evening. How long something takes, in whole hours."),
        ("Shopping with rupees", "Adding two prices under 100 rupees and working out the change."),
        ("Measuring length", "Centimetres and metres. Start at zero on the ruler. Choose the right unit."),
    ), ("M01", "M03", "M04")),
    Area("Words and stories", "Reading, speaking and writing", "Read together for ten minutes a day, and ask what may happen next.", (
        ("Naming words and doing words", "Nouns name a person, place, animal or thing. Verbs say what someone does."),
        ("Describing words", "Adjectives make a sentence clearer. Compare a plain sentence with a better one."),
        ("Joining words", "And, but, because and so. Choose the word that fits, and see how it changes the meaning."),
        ("Opposites and words that mean the same", "Six pairs of opposites and four pairs of similar words that a child uses."),
        ("Beginning, middle and end", "How a story is built: who and where, a problem, and how it is solved."),
        ("Finding the main idea", "A very short story, what it is mostly about, and which parts are only details."),
    ), ("L02", "L04")),
    Area("Science", "How things work, and testing ideas", "Try one safe thing at home, such as what floats in a bucket.", (
        ("What plants need to grow", "Water, light and air. The jobs of roots, stem, leaves and flowers."),
        ("How a butterfly grows", "Egg, caterpillar, chrysalis, butterfly."),
        ("Solid, liquid and gas", "Ice, water and steam. Heating melts and cooling freezes. Steam is hot and only for adults to handle."),
        ("What floats and what sinks", "Guess, test and look. Size alone does not decide. Do not explain density."),
        ("Day and night", "The Earth turns round once a day. The side facing the Sun has day. Never look at the Sun."),
        ("Magnets", "Magnets pull iron and most steel, not wood, plastic or paper. Two poles push or pull. Small magnets never go in the mouth."),
    ), ("G01",)),
    Area("Thinking and solving", "Clear thinking, patterns and plans", "Play a board game or a puzzle, and ask your child how the choice was made.", (
        ("Finding the pattern", "Repeating patterns and growing number patterns. Find the rule, then the next one."),
        ("Breaking a big job into steps", "Order the steps of a daily job, find the missing step, and see why order matters."),
        ("Fact or opinion", "A fact can be checked. An opinion is what someone thinks or likes."),
        ("Asking good questions", "Who, what, where, when, why and how. Which question finds out what you need."),
        ("Comparing numbers in a list", "A short list of things and how many. Which has most, which has least, and how many more."),
        ("If this, then that", "Simple reasoning: if it rains, we take an umbrella. What follows and what does not."),
    )),
    Area("Feelings and friends", "Knowing feelings, being kind, solving quarrels", "Talk about one good and one hard moment of the day.", (
        ("Naming my feelings", "Happy, sad, angry, worried, proud. All feelings are all right. Telling a trusted adult helps."),
        ("Calming down when angry", "Stop, breathe slowly, then use words. It is fine to walk away and ask an adult for help."),
        ("Being a good listener", "Look, wait for your turn, and say back what you heard."),
        ("Solving a quarrel", "Say what happened, listen to the other side, and find an answer that is fair for both. If someone hurts or scares you, tell an adult."),
        ("Trying again after a mistake", "Mistakes show what to practise. Say \"I cannot do it yet\" and try another way."),
        ("Being kind when someone is different", "People look, speak and learn in different ways. Include others, and ask politely."),
    )),
    Area("Body and health", "Food, sleep, movement and hygiene", "Play outside every day. Learn one new movement together.", (
        ("Washing hands well", "When to wash, soap on all parts for 20 seconds, rinse and dry."),
        ("Food that helps us grow", "Many kinds of food do different jobs. No food is called bad. Nothing about weight or body shape."),
        ("Why we need sleep", "Sleep helps the body rest and the brain remember. A calm routine before bed."),
        ("Looking after teeth", "Brush twice a day, morning and night, and see a dentist. Why sugar harms teeth."),
        ("What my heart and lungs do", "The heart moves blood, the lungs take in air. Both work faster when we run."),
        ("Good habits for eyes and back", "Rest from screens, sit up, go outside, and tell an adult if the board looks blurred."),
    )),
    Area("Art and making", "Imagination, music and working with the hands", "Keep paper, colours and old boxes where your child can reach them.", (
        ("Mixing colours", "With paint, red and yellow make orange, blue and yellow make green, red and blue make purple."),
        ("Shapes in things around us", "See circles, squares, triangles and rectangles in things, and draw things from them."),
        ("Loud, soft, fast and slow", "Words for music. Clap the same beat slowly and then fast."),
        ("Folding paper", "Fold on the line, press, and follow steps in order. Describe one simple fold in words."),
        ("Making up a character", "Who it is, what it likes, what it finds hard, and what it wants."),
        ("Making something new from old things", "Reuse a box or a bottle. Plan, make, test and improve. An adult does the cutting."),
    )),
    Area("Our world", "Places, nature and living together", "Let your child lead the way home, or water one plant every day.", (
        ("Reading a simple map", "A map is a view from above. Symbols, a key, and left and right."),
        ("North, south, east and west", "The four directions. The Sun rises in the east and sets in the west. Never look at the Sun."),
        ("The seven continents and the oceans", "Name the seven continents and the five oceans. India is in Asia."),
        ("People who help us", "Jobs such as nurse, farmer, cleaner and firefighter. Every honest job deserves respect."),
        ("Saving water", "Why clean water is precious, and four things a child can do at home."),
        ("Less rubbish", "Use less, use again, recycle. Wet and dry waste go in different bins."),
    )),
    Area("Safety and daily life", "Doing things alone, safely", "Give your child one real job at home, every day.", (
        ("Crossing the road", "Cross with an adult. Stop, look right, left and right again, listen, and walk. In India cars drive on the left."),
        ("When to ask an adult for help", "Know a trusted adult. In an emergency in India the number is 112. Say your name and where you are."),
        ("Staying safe online", "Never share a name, address, school, photo or password. Tell an adult if something feels wrong."),
        ("Fire and electricity safety", "Never touch sockets, wires, stoves or matches, and never put anything into a socket. In a fire go out, stay out, tell an adult and call 112."),
        ("Saving, spending and giving", "Needs and wants. Save a little each week for something you want."),
        ("Packing my own school bag", "Make a list, check tomorrow's timetable, and pack in the evening."),
    )),
)


def suggest(names: dict[str, str], made: set[str]) -> list[dict]:
    """`names` are the subjects there are, code -> name, and `made` the codes that really have a lesson: one that is being
    made or that failed is not suggested again, but does not count. The areas with the fewest of these topics and
    built-in skills come first, and an area whose topics are all there comes last. `next` is the first topic of an area that is not there yet."""
    there = {name.casefold() for name in names.values()}
    done = {names[code].casefold() for code in made}
    found = []
    for area in AREAS:
        open_topics = [{"topic": t, "brief": brief} for t, brief in area.topics if t.casefold() not in there]
        found.append({"area": area, "made": sum(t.casefold() in done for t, _ in area.topics) + sum(s in made for s in area.skills),
                      "next": open_topics[0] if open_topics else None, "later": open_topics[1:]})
    return sorted(found, key=lambda s: (s["next"] is None, s["made"]))
