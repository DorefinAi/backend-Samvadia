"""A slug never claims something its story does not say (owner, 22 Dec 2026: SHAV on a rescue in which nobody died).

The word list learns from reporters' slugs which word they write for another one (एक्सीडेंट -> ACCIDENT). Some of that is
only habit: divers are mostly in stories about a body, so गोताखोर was written as SHAV. For the words below that would put a
false claim into the slug, so one of them is only used when the story itself says it, in any of the ways listed. Holds
for the rules' words and for the trained model's.

The story is compared word by word: लाश is not in तलाश, आग is not in आगे. A * at the end means any ending.
"कोई मौत नहीं हुई" or "किसी की मौत नहीं हुई" does not say that somebody died.
"""
import re
import unicodedata
from functools import lru_cache

_FACTS: tuple[tuple[str, str], ...] = (
    # (the whole slug word, the ways a story says it)
    (r"SHAVA?|LAA?SH|DEAD(?:BODY)?|DEATHS?|BODY|MOT|MOTE|MOUT|MAUT|MAOT|MRIT(?:AK|AKA|YU)?|MRUT(?:AK|YU)?|NIDHAN|DEHANT",
     "मौत*|मृत*|मर गय*|मर गई|मर गए|मरे|मरने वाल*|मारे गए|मारे गये|मारा गया|मारी गई|शव|शवों|शवगृह|शवयात्रा|लाश|लाशें|लाशों|डेड|डेडबॉडी|बॉडी|दम तोड*"
     "|जान चली|जान गई|जान गंवा*|जान गवा*|जान ले ली|जान से हाथ|निधन*|देहांत*|देहान्त*|देहावसान*|स्वर्गवास*|चल बस*|हत्या*|आत्महत्या*|हत्यार*|कत्ल*"
     "|मर्डर*|सुसाइड*|खुदकुशी*|पोस्टमार्टम*|पोस्टमॉर्टम*|पोस्ट मार्टम|मोर्चरी*|मॉर्चरी*|मुर्दाघर*|अंतिम संस्कार*|अंतिम यात्रा|अंत्येष्टि|पार्थिव|शहीद*|शहादत|श्रद्धांजलि*"
     "|पुण्यतिथि*|कंकाल*|काल का ग्रास|काल के गाल|जिंदगी की जंग हार*|dead|deadbody|death|deaths|died|dies|body|bodies|killed|murder*|suicide*|shav|lash|laash"
     "|mot|maut|mout|mrit*"),
    (r"HATH?IYA|HATYA(?:KAND|RA|RE)?|MURDER|MARDAR|[KQ]ATA?L",
     "हत्या*|हत्यार*|मर्डर*|कत्ल*|मौत के घाट|मार डाल*|गला घोंट*|murder*|killed|hatya*"),
    (r"SUICIDE|SUSA?IDE|SUSAID|SUCIDE|A+TMA?HATYA|KHUDKUSHI",
     "आत्महत्या*|सुसाइड*|खुदकुशी*|फांसी*|फाँसी*|फंदे|फंदा|जान दे दी|जान दी|जीवन लीला|जीवनलीला|जहर खा*|जहर पी*|suicide*|aatmhatya|atmhatya|khudkushi"),
    (r"RAPE|REP|GANGRAPE|DUSHKARM|BALATKAR|POCSO|POKSO",
     "दुष्कर्म*|बलात्कार*|रेप|गैंगरेप*|ज्यादती|कुकर्म*|यौन|पॉक्सो|पोक्सो|पोस्को|rape*|gangrape|pocso|dushkarm*"),
    (r"GIR[A-Z]{0,3}FT?T?A+R(?:I|EE)?|ARREST(?:ED|ING)?|AREST",
     "गिरफ्त*|अरेस्ट*|दबोच*|पकड|पकडा|पकडे|पकडी|पकडकर|पकडने|पकडाया|पकडाए|हिरासत|डिटेन*|हत्थे|धरे गए|रंगे हाथ*|दस्तयाब*|शिकंजे|arrest*|detain*|giraft*|girft*"),
    (r"CHOR(?:I|O|ON|EE|IYA|IYAN)?|THEFT",
     "चोर|चोरी|चोरो|चोरों|चोरियां|चोरियाँ|चोरियों|चुरा*|सेंध*|नकबजन*|उडा ले*|पार कर दि*|पार कर ले*|हाथ साफ|थेफ्ट|theft*|thief|thieves|chor|chori|stolen|burgl*"),
    (r"LOOT|LUT|LOOTERA?|DAKAITI?|DACOITY?|SNATCH(?:ING|ER)?",
     "लूट*|लुटेर*|डकैत*|डाका|छीन*|झपट*|स्नैच*|loot*|robb*|dacoit*|dakait*|snatch*"),
    (r"FIRING|FAYRING|GOLI|GOLIBARI", "फायरिंग*|फायर कि*|फायर कर*|हवाई फायर|गोली*|गोलियां|गोलियाँ|गोलियों|मुठभेड*|एनकाउंटर*|firing|shot|goli*"),
    (r"ACB|TRAP|RISH[WV]A+T|GHUS|GHOOS", "एसीबी|ए सी बी|भ्रष्टाचार निरोध*|रिश्वत*|घूस*|ट्रैप*|ट्रेप*|acb|bribe*|rishwat*|rishvat*|trap|trapped"),
    (r"AAG|AG|FIRE|AGNIKAND|AA?GJANI",
     "आग|आगजनी*|अग्निकांड*|अग्निशमन*|जलकर|जल गय*|जल गई|जल गए|जल उठ*|जलने से|लपट*|झुलस*|धुआं|धुंआ|धुआँ|दमकल*|फायर ब्रिगेड|fire|aag|agnikand"),
    (r"ACC?IDENTS?|HADSA|HADSE|DURGHATNA",
     "हादस*|दुर्घटना*|टक्कर*|टकरा*|भिडंत*|भिड गय*|भिड गई|पलट*|एक्सीडेंट*|एक्सिडेंट*|ऐक्सीडेंट*|एक्सीडेन्ट*|कुचल*|रौंद*|चपेट|गिरने से|गिरकर|गिर गय*|गिर गई|गिर गए"
     "|अनियंत्रित|बेकाबू|डूब*|फिसल*|धंस*|ढह*|accident*|hadsa*|crash*|collision*|overturn*|durghatna*"),
    # An agency or a party (owner, 25 Dec 2026: NHAI on a story that never names it)
    (r"NHAI", "एनएचएआई*|एनएचआई|एन एच ए आई|राष्ट्रीय राजमार्ग*|नेशनल हाईवे*|नेशनल हाइवे*|हाईवे अथॉरिटी|हाइवे अथॉरिटी|nhai|national highway*"),
    (r"JDA", "जेडीए*|जे डी ए|जविप्रा|विकास प्राधिकरण*|jda|development authority"),
    (r"PWD", "पीडब्ल्यूडी*|पीडब्लूडी*|पी डब्ल्यू डी|सार्वजनिक निर्माण*|सानिवि|pwd|public works"),
    (r"PHED", "पीएचईडी*|जलदाय*|जन स्वास्थ्य अभियांत्रिकी*|जनस्वास्थ्य अभियांत्रिकी*|phed"),
    (r"CBI", "सीबीआई*|सी बी आई|केंद्रीय अन्वेषण*|केंद्रीय जांच ब्यूरो|cbi"),
    (r"NIA", "एनआईए*|एन आई ए|राष्ट्रीय जांच एजेंसी|राष्ट्रीय अन्वेषण*|nia"),
    (r"SOG", "एसओजी*|एस ओ जी|स्पेशल ऑपरेशन*|sog"),
    (r"BSF", "बीएसएफ*|बी एस एफ|सीमा सुरक्षा बल|bsf"),
    (r"RIICO", "रीको*|riico"),
    (r"BJP|BHAJPA", "भाजपा*|बीजेपी*|बी जे पी|भारतीय जनता पार्टी|bjp|bhajpa"),
    (r"CONGRESS", "कांग्रेस*|काँग्रेस*|कॉंग्रेस*|congress*"),
    (r"RLP", "आरएलपी*|आर एल पी|रालोपा|राष्ट्रीय लोकतांत्रिक पार्टी|rlp"),
)
_WORD = re.compile(r"[ऀ-ॣ०-९ॲ-ॿA-Za-z0-9]+|[।.!?\n]")
# सी.बी.आई. and N.H.A.I.: letters with full stops are one word, not sentences
_LETTER = r"(?:[a-z]|डब्ल्यू|डब्लू|क्यू|एक्स|वाई|जेड|एफ|एच|आई|एल|एम|एन|आर|एस|ए|बी|सी|डी|ई|जी|जे|के|ओ|पी|टी|यू|वी)"
_DOTTED = re.compile(rf"(?<![\wऀ-ॿ]){_LETTER}(?:\.\s?{_LETTER}(?![\wऀ-ॿ]))+")
_DENIED = re.compile(r" (?:कोई (?:[^ |]+ ){0,5}?|किसी (?:की|का|के) (?:[^ |]+ ){1,3}?)(?:नहीं|नही|ना|न)(?= )")


def _plain(text: str) -> str:
    """The story as single words with a space on each side, | between sentences, nukta and joiners away (पकड़ = पकड)."""
    text = re.sub("[़​-‍]", "", unicodedata.normalize("NFD", text)).lower()
    text = _DOTTED.sub(lambda m: re.sub(r"[.\s]", "", m[0]), text)
    words = [w if w[0] not in "।.!?\n" else "|" for w in _WORD.findall(text)]
    line = f" {' '.join(words)} "
    line = line.replace(" ए | सी | बी ", " एसीबी ").replace(" आत्म हत्या", " आत्महत्या")
    return _DENIED.sub(" ", line)


def _says(ways: str) -> re.Pattern:
    out = []
    for way in ways.split("|"):
        way = re.sub("़", "", unicodedata.normalize("NFD", way))
        out.append(re.escape(way.rstrip("*")) + (r"[^ ]*" if way.endswith("*") else ""))
    return re.compile(rf" (?:{'|'.join(out)})(?= )")


_COMPILED = tuple((re.compile(slug), _says(ways)) for slug, ways in _FACTS)
_plain_story = lru_cache(maxsize=32)(_plain)


def unsaid(word: str, story: str) -> bool:
    """The slug word claims one of the facts above and the story does not say it anywhere."""
    for slug, says in _COMPILED:
        if slug.fullmatch(word):
            return not says.search(_plain_story(story))
    return False
