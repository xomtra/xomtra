import sys,signal; sys.path.insert(0,'spike/evaluation/tests')
signal.signal(signal.SIGINT, signal.default_int_handler)
import mutate_harness as m
from concurrent.futures import ThreadPoolExecutor
T="spike/evaluation/tests/"
first={m.PILOT:["test_pilot.py","test_findings_410.py"],m.RUNNER:["test_runner.py","test_findings_368.py","test_findings_410.py","test_findings_432.py","test_trial_negative.py"],m.HARNESS:["test_findings_362.py"],
 m.BUDGET:["test_findings_374.py","test_findings_410.py","test_findings_362.py"],m.CLIENT:["test_findings_374.py"],m.HOME:["test_findings_370.py","test_findings_424.py"],m.BACKUPS:["test_backups.py","test_findings_424.py"],m.SERVER:["test_backups.py"]}
def one(x):
    name,old,new=x
    src=(m.ROOT/name).read_text()
    if src.count(old)!=1: return f"does not apply {old!r}"
    order=[m.TESTS[name],*(T+f for f in first.get(name,["test_trial.py","test_findings_432.py"]))]
    order+= [f for f in m.FOUND if f not in order]
    c=m.tested(name,src.replace(old,new),order)
    return "seen" if c==1 else f"exit {c}: {old!r} -> {new!r}"
k,n=int(sys.argv[1]),int(sys.argv[2])
tests=[*dict.fromkeys([*m.TESTS.values(),*m.FOUND])]
if c:=m.tested(m.HOME,(m.ROOT/m.HOME).read_text(),tests): sys.exit(f"the tests fail without a fault: {c}")
bad=0
todo=m.FAULTS[k::n]
with ThreadPoolExecutor(4) as p:
    for x,r in zip(todo,p.map(one,todo)):
        bad+=r!="seen"; print(r,x[0],repr(x[1])[:90],flush=True)
print("RESULT",len(todo)-bad,"of",len(todo)); sys.exit(bool(bad))
