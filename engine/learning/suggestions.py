"""Topics the app suggests for ages 7 to 9 (MAKE-8), so that lessons cover more than sums and spelling.

A fixed list written by hand, not by an LLM: the parent sees the same ideas every time, and nothing about the child is
used or sent. In each area the topics are in a good order to learn them, basics first. `skills` are the built-in ones that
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
        ("Hundreds, tens and ones", "What each digit is worth in a number up to 999. In 352 the 3 is worth 300, the 5 is worth 50 and the 2 is worth 2. Tell it in words."),
        ("Odd and even numbers", "Even numbers make pairs with nothing left over. Look at the last digit: 0, 2, 4, 6 or 8 is even."),
        ("Adding in your head", "Make a ten, or add the tens first and then the ones. Guess roughly first, then see if the answer makes sense."),
        ("Skip counting to times tables", "Count in 2s, 5s and 10s. Equal groups. 3 groups of 5 is 3 × 5 = 15."),
        ("Sharing equally", "Dividing as sharing into equal groups, only with no remainder. Link it to times tables."),
        ("Halves and quarters", "Equal parts of one whole, told with things that are shared equally, not with drawings of shapes. Two halves and four quarters make one whole. Parts that are not equal are not halves."),
        ("Story sums", "Read slowly, find what is asked, choose to add, take away, multiply or share, then check. One step only."),
        ("Shopping with rupees", "Adding two prices under 100 rupees and working out the change."),
        ("Days, weeks and months", "7 days in a week, 12 months in a year, about 30 days in a month. Counting on by whole weeks."),
        ("Hours and minutes", "60 minutes make an hour and 24 hours make a day. Morning and evening. How long something takes, in whole hours."),
        ("Measuring length", "Centimetres and metres. Start at zero on the ruler. Choose the right unit."),
        ("Kilograms and litres", "Heavy things in kilograms, light things in grams, drinks in litres and millilitres. 1000 grams make 1 kilogram. Choose the right unit."),
    ), ("M01", "M03", "M04")),
    Area("Words and stories", "Reading, speaking and writing", "Read together for ten minutes a day, and ask what may happen next.", (
        ("Naming words and doing words", "Nouns name a person, place, animal or thing. Verbs say what someone does."),
        ("Describing words", "Adjectives make a sentence clearer. Compare a plain sentence with a better one."),
        ("Joining words", "And, but, because and so. Choose the word that fits, and see how it changes the meaning."),
        ("Opposites and words that mean the same", "Six pairs of opposites and four pairs of similar words that a child uses."),
        ("Beginning, middle and end", "How a story is built: who and where, a problem, and how it is solved."),
        ("Finding the main idea", "A very short story, what it is mostly about, and which parts are only details."),
        ("One and many", "Cat and cats, box and boxes, baby and babies. A few words change in their own way: child and children, foot and feet."),
        ("Yesterday, today and tomorrow", "How a doing word changes: I played, I play, I will play. A few common ones that change more: go and went, come and came."),
        ("How, when and where", "Words that tell more about what someone does: slowly, early, outside. Build one longer sentence step by step."),
        ("Reading between the lines", "Finding out what a story does not say. She took an umbrella and boots: what is the weather? Say which words helped you."),
        ("Telling others what happened", "Speaking clearly: who, where, what came first, next and last. Speak slowly and look at the listener."),
        ("Writing a thank you letter", "Dear, what you are thankful for, why you liked it, and your name at the end."),
    ), ("L02", "L04")),
    Area("Science", "How things work, and testing ideas", "Try one safe thing at home, such as what floats in a bucket.", (
        ("Living and not living", "Living things grow, need food and water, and have young ones. A car moves but does not live. Plants are alive."),
        ("What plants need to grow", "Water, light and air. The jobs of roots, stem, leaves and flowers."),
        ("Air is all around us", "We cannot see air but we can feel wind. Air fills a balloon and a bag. We need it to breathe. Never put a bag over the head."),
        ("How a butterfly grows", "Egg, caterpillar, chrysalis, butterfly."),
        ("Solid, liquid and gas", "Ice, water and steam. Heating melts and cooling freezes. Steam is hot and only for adults to handle."),
        ("What floats and what sinks", "Guess, test and look. Size alone does not decide. Do not explain density."),
        ("Day and night", "The Earth turns round once a day. The side facing the Sun has day. Never look at the Sun."),
        ("Light and shadows", "A shadow is made when something blocks light. Nearer to the lamp means a bigger shadow. Never look at the Sun."),
        ("The Sun and its planets", "The Sun is a star. Eight planets go round it, and the Earth is the third. The Moon goes round the Earth."),
        ("Magnets", "Magnets pull iron and most steel, not wood, plastic or paper. Two poles push or pull. Small magnets never go in the mouth."),
        ("What animals eat", "Some eat plants, some eat other animals, some eat both. A simple food chain that starts with a plant. Nothing frightening."),
        ("How animals fit the place they live", "A camel in the desert, a fish in water, a polar bear in the cold. Which part of the body helps, and how."),
        ("Where rain comes from", "The Sun warms water, and some of it goes into the air as a gas that we cannot see. High up it cools into tiny drops, which make clouds. Rain falls and flows back to rivers and seas."),
        ("Pushes and pulls", "A push or a pull can start, stop, turn or speed up a thing. Things slide more easily on smooth floors than on rough ones."),
        ("How sounds are made", "Something shakes quickly and the air carries it to our ears. Feel your throat when you hum. Loud sounds can harm ears."),
    ), ("G01",)),
    Area("Thinking and solving", "Clear thinking, patterns and plans", "Play a board game or a puzzle, and ask your child how the choice was made.", (
        ("The same and different", "Compare two things, such as a bicycle and a car: what is the same, and what is different."),
        ("Sorting and the odd one out", "Put things in groups by one rule, name the rule, and say why one does not belong. There may be more than one good rule, so each question must name the rule."),
        ("Finding the pattern", "Repeating patterns and growing number patterns. Find the rule, then the next one."),
        ("Breaking a big job into steps", "Order the steps of a daily job, find the missing step, and see why order matters. Only about the order, not about exact wording."),
        ("Fact or opinion", "A fact can be checked. An opinion is what someone thinks or likes."),
        ("Asking good questions", "Who, what, where, when, why and how. Which question finds out what you need."),
        ("Comparing numbers in a list", "A short list of things and how many. Which has most, which has least, and how many more."),
        ("If this, then that", "Simple reasoning: if it rains, we take an umbrella. What follows and what does not."),
        ("Why did it happen", "Cause and effect. The plant dried up because nobody watered it. Two things that happen together are not always cause and effect."),
        ("Certain, possible or impossible", "Words for chance, with everyday examples. Something can be possible but not likely."),
        ("Thinking of many ideas", "Find many uses for one thing, such as a cardboard box. First collect ideas without judging, then choose the best."),
        ("Making a good choice", "Say what you can choose, find one good and one bad thing about each, then decide."),
        ("Working backwards", "Start from the end to find the beginning. School starts at 8, the way takes 1 hour, so leave at 7. Small whole numbers only."),
    )),
    Area("Feelings and friends", "Knowing feelings, being kind, solving quarrels", "Talk about one good and one hard moment of the day.", (
        ("Naming my feelings", "Happy, sad, angry, worried, proud. All feelings are all right. Telling a trusted adult helps."),
        ("Calming down when angry", "Stop, breathe slowly, then use words. It is fine to walk away and ask an adult for help."),
        ("Being a good listener", "Look, wait for your turn, and say back what you heard."),
        ("Solving a quarrel", "Say what happened, listen to the other side, and find an answer that is fair for both. If someone hurts or scares you, tell an adult."),
        ("Trying again after a mistake", "Mistakes show what to practise. Say \"I cannot do it yet\" and try another way."),
        ("Being kind when someone is different", "People look, speak and learn in different ways. Include others, and ask politely."),
        ("How does the other person feel", "Look at the face, the voice and what happened. Ask kindly, because we can guess wrong."),
        ("Making a new friend", "Smile, say your name, ask to play, and find something you both like. A no is not the end."),
        ("Losing a game well", "Feeling sad is all right. Say well played, and think of what was fun. Winners are kind too."),
        ("Saying sorry and making it right", "Say what you did, say sorry, and help to repair it. A real sorry means trying not to do it again."),
        ("Telling the truth", "Why people trust us when we are honest, even about a mistake. Telling the truth can need courage."),
        ("When I feel worried", "Everybody worries at times. Name the worry, breathe slowly, and tell a trusted adult. A worry that stays needs a grown up's help."),
        ("When someone is unkind again and again", "This is bullying and it is never your fault. Stay with friends, say stop, go away, and tell an adult until someone helps. If you see it, help the other child by telling."),
        ("Saying thank you", "Noticing what others do for us. Say what you are thankful for. Three good things about today."),
    )),
    Area("Body and health", "Food, sleep, movement and hygiene", "Play outside every day. Learn one new movement together.", (
        ("My five senses", "Seeing, hearing, smelling, tasting and touching, and which part of the body does each. Some people use one sense less and others more."),
        ("Washing hands well", "When to wash, soap on all parts for 20 seconds, rinse and dry."),
        ("Germs and how they spread", "Germs are too small to see and some make us ill. Cough into the elbow, wash hands, do not share cups when ill."),
        ("Food that helps us grow", "Many kinds of food do different jobs. No food is called bad. Nothing about weight or body shape."),
        ("Why we need sleep", "Sleep helps the body rest and the brain remember. A calm routine before bed."),
        ("Looking after teeth", "Brush twice a day, morning and night, and see a dentist. Why sugar harms teeth."),
        ("What my heart and lungs do", "The heart moves blood, the lungs take in air. Both work faster when we run."),
        ("Good habits for eyes and back", "Rest from screens, sit up, go outside, and tell an adult if the board looks blurred."),
        ("Bones and muscles", "Bones hold us up and protect us. Muscles pull bones so that we can move. Playing makes both strong."),
        ("Where my food goes", "Mouth, food pipe, stomach, then the long intestines. Why we chew well. Keep it simple and polite."),
        ("Drinking water on hot days", "We lose water when we sweat. Drink before you are very thirsty, rest in the shade, and tell an adult if you feel dizzy."),
        ("Is this water safe to drink", "Clear water can still have germs. Drink boiled or filtered water. Never drink from a puddle, a river or a flood."),
        ("Warming up and stretching", "Move slowly first, then faster. Stretch gently and stop if it hurts. Rest after playing."),
    )),
    Area("Art and making", "Imagination, music and working with the hands", "Keep paper, colours and old boxes where your child can reach them.", (
        ("Mixing colours", "With paint, red and yellow make orange, blue and yellow make green, red and blue make purple."),
        ("Shapes in things around us", "See circles, squares, triangles and rectangles in things, and draw things from them."),
        ("Loud, soft, fast and slow", "Words for music. Clap the same beat slowly and then fast."),
        ("Folding paper", "Fold on the line, press, and follow steps in order. Describe one simple fold in words."),
        ("Making up a character", "Who it is, what it likes, what it finds hard, and what it wants."),
        ("Making something new from old things", "Reuse a box or a bottle. Plan, make, test and improve. An adult does the cutting."),
        ("Light and dark shades", "White paint makes a colour lighter, a little black makes it darker. Light and dark make a picture look deeper."),
        ("Two halves that match", "Symmetry in a butterfly and in a folded paper. If you fold it, both sides fit. Not everything has it."),
        ("High and low sounds", "A small bell sounds high and a big drum sounds low. High is not the same as loud."),
        ("Kinds of instruments", "Some have strings, some are blown and some are hit: sitar and violin, flute, tabla and drum."),
        ("Acting with face and voice", "Show glad, tired or surprised with the face, the body and the voice. Say one sentence in three ways."),
        ("Telling a story in four pictures", "Plan a comic: who and where, a problem, trying, and the end. Few words in each picture."),
        ("Folk paintings of India", "Warli from Maharashtra: white figures made of circles, triangles and lines on a brown wall. Madhubani from Bihar: bright colours, fish, birds and flowers, and no empty space. Describe them in words and ask only about the words. See real ones with an adult."),
    )),
    Area("Our world", "Places, nature and living together", "Let your child lead the way home, or water one plant every day.", (
        ("Reading a simple map", "A map is a view from above. Symbols, a key, and left and right."),
        ("North, south, east and west", "The four directions. The Sun rises in the east and sets in the west. Never look at the Sun."),
        ("The seven continents and the oceans", "Name the seven continents and the five oceans. India is in Asia."),
        ("People who help us", "Jobs such as nurse, farmer, cleaner and firefighter. Every honest job deserves respect."),
        ("Saving water", "Why clean water is precious, and four things a child can do at home."),
        ("Less rubbish", "Use less, use again, recycle. Wet and dry waste go in different bins."),
        ("Deserts, mountains, forests and seas", "What each place is like, and one plant or animal that lives there. Not all deserts are hot."),
        ("Why trees matter", "Shade, fruit, homes for birds, cleaner air, and roots that hold the soil. How to care for a young tree."),
        ("Being kind to animals", "Animals feel pain and fear. Do not tease or chase. Ask before you touch a pet, and stay away from animals you do not know. If an animal bites or scratches you, tell an adult at once, wash the place with soap and running water, and see a doctor the same day."),
        ("From the farm to my plate", "How rice or wheat grows, is cut, cleaned, carried, sold and cooked. Many people work for one meal, so do not waste it."),
        ("Where electricity comes from", "It can be made from coal, moving water, wind and sunlight, and comes to us through wires. Switch off what you do not use."),
        ("Why we have rules", "Rules keep people safe and make things fair. A game with no rules. How to ask for a change politely."),
        ("Being a good neighbour", "Greet, keep shared places clean, keep the noise down, and help where you can together with your family."),
    )),
    Area("Safety and daily life", "Doing things alone, safely", "Give your child one real job at home, every day.", (
        ("Crossing the road", "Cross with an adult. Stop, look right, left and right again, listen, and walk. In India cars drive on the left."),
        ("When to ask an adult for help", "Know a trusted adult. In an emergency in India the number is 112, said one, one, two. Say your name and where you are."),
        ("If I get lost", "Stop, stay where people are, and ask a police officer, a guard or a shop worker. Stay there with them until your family comes. Do not go to another place or into a car with anyone. Know your name and a parent's phone number."),
        ("My body belongs to me", "You may say no to a touch you do not like, also from someone you know. Nobody may ask you to keep a touch secret. It is never your fault. Tell a trusted adult until someone helps. Calm, with no details. A doctor may need to look when you are ill, with your parent there."),
        ("Safe near water", "Only go near water with an adult, also when it is shallow. Do not run beside a pool. If someone falls in, shout for help and do not jump in."),
        ("Staying safe online", "Never share a name, address, school, photo or password. Tell an adult if something feels wrong."),
        ("Fire and electricity safety", "Never touch sockets, wires, stoves or matches, and never put anything into a socket. In a fire go out, stay out, tell an adult and call 112, said one, one, two."),
        ("Saving, spending and giving", "Needs and wants. Save a little each week for something you want."),
        ("Packing my own school bag", "Make a list, check tomorrow's timetable, and pack in the evening."),
        ("Safe in a thunderstorm", "Go inside a building or a closed car when you hear thunder. An auto rickshaw, a cycle or an open shed is not safe. Never stand under a tree, in open ground or near water. Wait 30 minutes after the last thunder."),
        ("Safe on a cycle and in a car", "Wear a helmet on every cycle or scooter ride. In a car sit in the back with the belt or child seat on. Get out on the side away from traffic."),
        ("Medicines and cleaning things", "Only take medicine from a trusted adult. Never taste, smell or mix things from bottles. Some look like sweets or drinks. If it happens, tell an adult at once."),
        ("Small cuts and small burns", "Call an adult at once. Hold a small burn under cool running water straight away, for 20 minutes, with no ice, butter or toothpaste. Wash a small cut with clean water, press it with a clean cloth and cover it."),
        ("What to do in an earthquake", "Drop down, get under a strong table, cover your head and hold on until the shaking stops. With no table, crouch by an inside wall away from windows and cover your head with your arms. Do not use a lift. When the shaking stops, walk out calmly with an adult. Outside, stay away from buildings, trees and wires. Calm: practise it like a game."),
        ("Helping in the kitchen", "Jobs with no fire and no knife: wash vegetables, mix, lay the table, wipe up. Clean hands first."),
        ("Keeping my things in order", "A place for each thing, put it back after use, ten minutes a day. Finding things gets easier."),
    )),
    Area("Learning how to learn", "Attention, memory and good study habits", "Ask your child to teach you one thing from today.", (
        ("Getting ready to study", "A quiet place, only the things you need, water, and one clear task. Screens away."),
        ("One thing at a time", "Attention is like a torch: it shines best on one place. What pulls us away, and how to come back."),
        ("Remembering by asking myself", "Close the book and try to remember. It feels harder than reading again but works better. Then check."),
        ("A little every day", "Ten minutes on many days helps more than one long time. Learn it, then ask yourself again after a day and after a week."),
        ("Explaining it to someone", "If I can say it in my own words, I understand it. Where I get stuck, I look again."),
        ("What to do when I am stuck", "Read it again, try a smaller part, try another way, then ask for help and say what you have tried. Only about ways to study, not about feelings."),
        ("Checking my own work", "Read it slowly, look for one kind of mistake at a time, and do a sum again in another way."),
        ("Planning my homework", "Write down what is due, start with what is due first, guess how long it takes, and take short breaks."),
        ("Finding facts in a book", "The contents page is at the front and lists the parts. The index is at the back and lists words from A to Z."),
        ("Making short notes", "Write only the most important words, not whole sentences. Use them to tell it again."),
        ("Choosing a goal", "A small goal that you can check, such as reading 5 pages a day, and the next step. Change it if it does not fit."),
        ("Practising something hard", "Go slowly, practise the difficult part more than the easy part, and notice what got better."),
    )),
    Area("Machines and computers", "How things are built, and clear instructions", "Take turns being the robot: do exactly what the other one says.", (
        ("Gears that turn together", "Wheels with teeth. When one turns, the one that touches it turns the other way. A small one turns faster than a big one. Look at a hand beater or a clock."),
        ("Levers and pulleys", "A seesaw is a lever. A pulley is a wheel with a rope that helps to lift, as at a well or a flag."),
        ("Building something strong", "A wide base helps a tower to stand. Folded paper holds more than flat paper. Test it, then make it better."),
        ("A battery, a wire and a lamp", "Electricity flows only when the path goes all the way round. Only small torch batteries with an adult, never a socket. Never join the two ends of a battery with only a wire: it gets hot."),
        ("What a computer does", "It takes something in, works on it, and gives something out. Keys and touch go in, pictures and sound come out."),
        ("Giving exact instructions", "A computer does exactly what it is told. Write the steps for one small job so that nobody can get them wrong."),
        ("Repeating steps", "Say repeat 4 times instead of writing the same step 4 times. Find the part that repeats in a dance or a pattern."),
        ("Finding the mistake in a plan", "Follow the steps one by one, find the first one that goes wrong, change only that and try again."),
        ("How a message travels", "It is cut into small parts, goes through wires and radio waves to other computers, and is put together again."),
        ("What a robot can do", "It senses, decides by its program and moves. It is good at the same job many times. It has no feelings."),
        ("Computers that talk like people", "They learned from very many texts. They can help, but they make mistakes and are not a person. Check with a book or an adult, and never tell them private things."),
        ("Is it true", "Not everything on a screen is true, and pictures can be changed. Who says it, how do they know, and does another good source agree."),
    )),
    Area("India, now and long ago", "The country, its people and its past", "Ask a grandparent or an older neighbour what was different when they were small.", (
        ("The flag and other signs of India", "The flag is saffron, white and green, with a blue wheel of 24 spokes. The tiger is the national animal, the peacock the national bird and the lotus the national flower."),
        ("States and capitals", "India is made of states and union territories. New Delhi is the capital. Rajasthan and Jaipur, Kerala and Thiruvananthapuram, West Bengal and Kolkata, Tamil Nadu and Chennai. Leave out borders."),
        ("Many languages, one country", "People speak hundreds of languages. The word for hello or water in three of them, in English letters. No language is better than another."),
        ("Festivals of many people", "Families celebrate different festivals, such as Diwali, Eid, Christmas, Pongal and Guru Nanak Jayanti. What they share: family, food and giving. Treat all of them alike, with no story of a faith."),
        ("Summer, rain and winter", "The seasons in most of India, what the monsoon brings, and why farmers wait for it. Seasons differ from place to place."),
        ("Rivers and mountains of India", "The Himalayas are the highest mountains. The Ganga flows to the Bay of Bengal, the Narmada to the Arabian Sea. Why people live near rivers."),
        ("Food from different places", "Rice grows where there is much water, wheat where it is drier and cooler. One dish from north, south, east and west."),
        ("Life before electricity", "Lamps, wells, letters and games from long ago. What was harder, and what was good. Some homes still use wells and lamps today: speak of them with respect."),
        ("Cities from more than 4000 years ago", "Harappa and Mohenjo-daro had straight streets, brick houses, wells and drains. People made beads and pots. They are in Pakistan today; Dholavira and Lothal are in India."),
        ("Famous old buildings", "The Taj Mahal in Agra is white marble, the Gateway of India in Mumbai is yellow basalt, and the Hawa Mahal in Jaipur is red and pink sandstone. The Konark Sun Temple in Odisha is stone, shaped like a huge chariot. Why we do not scratch or litter there."),
        ("Independence Day and Republic Day", "India became free on 15 August 1947. On 26 January 1950 its Constitution, the main book of rules, came into use. Nothing violent."),
        ("How people choose together", "Voting: each citizen from the age of 18 has one vote, and it is secret. Try it in class with a game to play. No parties and no politicians."),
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
