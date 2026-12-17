"""Offline metric tests. Synthetic records, no disk copy of the travel corpus needed."""
from eval.audit_architecture import retime, route_id, score


def test_retime_redistributes_waits_and_respects_unknowns():
    assert retime([-20, 21]) == 0
    assert retime([-80, 43, 12]) == 25
    assert retime([None, 20]) is None
    assert retime([]) == 0


def test_two_endpoints_and_mode_required_for_comparison():
    a = {"lat":1,"lng":2}
    b = {"lat":2,"lng":3,"transit_from_prev":{"minutes":5,"basis":"routed","mode":"walk"}}
    assert route_id(a,b) == ((1,2),(2,3),"walk")
    assert route_id({},b) is None
    assert route_id(a,{**b,"transit_from_prev":{"basis":"straight_line_estimate"}}) is None


def test_reachable_prefix_resets_each_day_and_counts_once():
    def stop(pid, start, end, need):
        return dict(name=pid,place_id=pid,kind="visit",start=start,end=end,lat=1,lng=2,
                    transit_from_prev=dict(minutes=need,basis="routed",mode="walk"))
    d1 = [stop("a","09:00","09:45",0),stop("b","10:00","11:00",16),
          stop("c","11:10","12:00",12),stop("d","13:00","14:00",10)]
    d2 = [stop("d","09:00","10:00",0), stop("a","10:10","11:00",10)]
    row = dict(id="test",type="T1",corpus="dt",itinerary=dict(days=[dict(date="2026-12-19",items=d1),dict(date="2026-12-20",items=d2)],violations=[]),
               check=dict(hard=0,must=dict(scheduled=4,silent=[],explained=[])))
    result = score("B0",row,{"dt":set("abcd")},{})
    assert (result["scheduled"],result["on_path"],result["bad"]) == (4,3,1)
    assert result["days_initially_bad"] == 1 and result["days_over"] == 0
    d1[1]["lat"] = None
    result = score("B0",row,{"dt":set("abcd")},{})
    assert (result["on_path"],result["on_path_upper"],result["days_complete"]) == (2,4,1)
