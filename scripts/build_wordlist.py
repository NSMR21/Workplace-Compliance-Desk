"""Build common/cdesk/wordlist.txt: the words the PII screen treats as ordinary vocabulary.

A capitalised word in a question that is NOT in this list is treated as a person's name and the
request is rejected (section 13 of the brief: synthetic data only; see docs/INCIDENT_LOG.md INC-011).

The list is the union of
  * whole English words from the embedding model's WordPiece vocabulary (all-MiniLM-L6-v2),
  * every word in the indexed statutes (chunks.jsonl written by the ingest pipeline),
  * every word in the evaluation questions,
  * Indian states and union territories, major cities, months, weekdays and festivals,
minus common first names, so that "Ravi" or "John" counts as a name even though the dictionary
knows it. Names that are everyday words ("Mark", "Will", "Hope") are deliberately not removed.

    python scripts/build_wordlist.py --vocab <path to vocab.txt> --chunks <path to chunks.jsonl>
(vocab.txt is in the model cache, e.g. docker compose run --rm --entrypoint "" retriever
 find /models -name vocab.txt; chunks.jsonl is /data/index/chunks.jsonl in the retriever.)
"""
import argparse
import json
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORD = re.compile(r"[A-Za-z]{2,}")

PLACES_AND_DATES = """
andhra pradesh arunachal assam bihar chhattisgarh goa gujarat haryana himachal jharkhand karnataka kerala
madhya maharashtra manipur meghalaya mizoram nagaland odisha orissa punjab rajasthan sikkim tamil nadu telangana
tripura uttar uttarakhand bengal andaman nicobar chandigarh dadra nagar haveli daman diu delhi jammu kashmir
ladakh lakshadweep puducherry pondicherry mumbai bombay chennai madras kolkata calcutta bengaluru bangalore
hyderabad secunderabad pune ahmedabad surat jaipur lucknow kanpur nagpur indore bhopal patna vadodara noida
gurugram gurgaon ghaziabad coimbatore kochi cochin thiruvananthapuram trivandrum visakhapatnam vijayawada
mysuru mysore mangaluru mangalore guntur warangal tirupati madurai nashik ranchi bhubaneswar guwahati dehradun
january february march april may june july august september october november december
monday tuesday wednesday thursday friday saturday sunday
diwali deepavali holi eid christmas pongal onam dussehra dasara navratri ugadi sankranti ramzan ramadan
""".split()

# Common first names to treat as names even where the dictionary knows them. Everyday English words
# that are also names (mark, will, bill, grace, hope, joy, rose, ram, sunny, frank) are left out on
# purpose: blocking them would reject ordinary questions.
FIRST_NAMES = """
ravi lakshmi sai krishna raj rahul amit anil sunil suresh ramesh mahesh ganesh rajesh ramya kavya divya pooja
neha anjali arjun rohit vijay ajay sanjay kiran arun deepak manoj vinod srinivas srinivasan ramu raju mohan
gopal harish naveen praveen santosh ashok anand sachin rakesh mukesh dinesh sunita anita geeta gita sita radha
meena rekha lata uma usha asha latha swathi sneha nisha shreya ananya aditya karthik kartik vikram vivek akash
rohan varun tarun nikhil manish girish satish prakash venkat nagesh naga vamsi chaitanya teja priya sreeram
sriram nivas mohammed mohammad muhammad ahmed fatima ayesha imran salman james robert michael david richard
joseph thomas charles mary patricia jennifer linda elizabeth barbara susan jessica sarah karen peter paul
george steven kevin brian emily emma olivia sophia daniel matthew anthony andrew joshua ryan john
""".split()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--vocab", required=True, help="WordPiece vocab.txt of the embedding model")
    ap.add_argument("--chunks", required=True, help="chunks.jsonl written by retriever.ingest")
    ap.add_argument("--out", default=str(ROOT / "common" / "cdesk" / "wordlist.txt"))
    a = ap.parse_args()

    words = {w for w in Path(a.vocab).read_text(encoding="utf-8").split() if re.fullmatch(r"[a-z]{2,}", w)}
    for line in Path(a.chunks).read_text(encoding="utf-8").splitlines():
        c = json.loads(line)
        words |= {w.lower() for k in ("body", "label", "statute", "section_title", "chapter_title")
                  for w in WORD.findall(str(c.get(k) or ""))}
    scenarios = yaml.safe_load((ROOT / "eval" / "scenarios.yaml").read_text(encoding="utf-8"))
    for s in scenarios["scenarios"] if isinstance(scenarios, dict) else scenarios:
        words |= {w.lower() for w in WORD.findall(s["question"])}
    words |= set(PLACES_AND_DATES)
    words -= set(FIRST_NAMES)
    Path(a.out).write_text("\n".join(sorted(words)) + "\n", encoding="utf-8", newline="\n")
    names = Path(a.out).with_name("first_names.txt")   # also matched in lower case ("sreeram resigned ...")
    names.write_text("\n".join(sorted(set(FIRST_NAMES))) + "\n", encoding="utf-8", newline="\n")
    print(f"wrote {len(words)} words to {a.out} and {len(set(FIRST_NAMES))} names to {names}")


if __name__ == "__main__":
    main()
