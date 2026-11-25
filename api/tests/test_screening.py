"""The cheap local first pass (app/screening.py): what is decided locally, what is sent, what is shared."""
import functools

import pytest

from app import handler_fixed
from app.screening import CLEAR_SCORES, classify, frame_scores, plan

from .docs import frame, video

SCENERY = dict(skin_ratio=0.05, ages=())


def near(phash: str, bit: int) -> str:
    """phash with one bit flipped: the same picture, slightly changed."""
    return f"{int(phash, 16) ^ (1 << bit):016x}"


# ---- classifying one frame ----------------------------------------------------------------------

@pytest.mark.parametrize("signals,kind", [
    (dict(skin_ratio=0.05, ages=()), "clear"),                        # no faces, low skin
    (dict(skin_ratio=0.1, ages=(31, 40)), "low_risk"),                 # adults well over 18
    (dict(skin_ratio=0.1, ages=(31, 22)), "uncertain"),                # one face under 25
    (dict(skin_ratio=0.1, ages=(16,)), "uncertain"),                   # looks under 18
    (dict(skin_ratio=0.45, ages=()), "uncertain"),                     # no faces, but skin
    (dict(skin_ratio=0.85, ages=(30, 29)), "uncertain"),               # explicit candidate
    (dict(skin_ratio=0.05, ages=(), ocr_text="16yo"), "uncertain"),     # flagged text
    (dict(skin_ratio=0.05, ages=(), ocr_text="sunset at the beach"), "clear"),
])
def test_classify(signals, kind):
    assert classify(frame(**signals)) == kind


def test_missing_or_inconsistent_signals_are_never_clear():
    missing = frame(**SCENERY)
    del missing["skin_ratio"]
    assert classify(missing) == "uncertain"
    assert classify(frame(skin_ratio=0.05, ages=(), face_count=2)) == "uncertain"   # 2 faces, no ages
    assert classify(frame(skin_ratio="lots", ages=())) == "uncertain"
    assert classify("not a frame") == "uncertain"


# ---- planning a video ---------------------------------------------------------------------------

def test_clear_frames_are_never_sent():
    p = plan([frame(**SCENERY) for _ in range(10)])
    assert p.send == [] and p.kinds == ["clear"] * 10


def test_low_risk_frames_send_one_frame_per_shot():
    shot_a = [frame(phash=near("c3a1f0e29b7d4410", i % 4)) for i in range(5)]
    shot_b = [frame(phash="0f0f0f0f0f0f0f0f", scene_change=(i == 0)) for i in range(5)]
    p = plan(shot_a + shot_b)
    assert p.send == [0, 5]
    assert all(p.represented_by[i] == 0 for i in range(1, 5))
    assert all(p.represented_by[i] == 5 for i in range(6, 10))


def test_a_new_face_in_a_shot_gets_its_own_frame():
    frames = [frame(ages=(31,)) for _ in range(3)] + [frame(ages=(31, 34)) for _ in range(3)]
    assert plan(frames).send == [0, 3]


def test_phash_moving_far_starts_a_new_shot_even_without_scene_change():
    frames = [frame(), frame(), frame(phash="0f0f0f0f0f0f0f0f"), frame(phash="0f0f0f0f0f0f0f0f")]
    assert plan(frames).send == [0, 2]


def test_uncertain_frames_share_only_with_near_identical_neighbours():
    base = dict(skin_ratio=0.86, ages=(30, 29))
    frames = [
        frame(**base),
        frame(**base, phash=near("c3a1f0e29b7d4410", 3)),              # same picture: shared
        frame(skin_ratio=0.95, ages=(30, 29)),                          # skin jumped: sent
        frame(skin_ratio=0.95, ages=(30, 23)),                          # an age changed: sent
        frame(skin_ratio=0.95, ages=(30, 23), scene_change=True),       # new shot: sent
    ]
    p = plan(frames)
    assert p.send == [0, 2, 3, 4]
    assert p.represented_by == {1: 0}


def test_frame_scores_cover_every_frame():
    frames = [frame(**SCENERY), frame(), frame(), frame(skin_ratio=0.9, ages=(30,))]
    p = plan(frames)
    assert p.send == [1, 3]
    paid = {1: {"real_person": 0.02}, 3: {"explicit": 0.91}}
    scores = frame_scores(p, paid)
    assert scores == [CLEAR_SCORES, {"real_person": 0.02}, {"real_person": 0.02}, {"explicit": 0.91}]


def test_a_sent_frame_without_a_paid_result_is_not_scored():
    p = plan([frame()])
    assert frame_scores(p, {}) == [{}]


# ---- end to end: one image and one 60-second video ------------------------------------------------

def run(store, provider, doc, workspace="ws_verified"):
    media = store.create_media(workspace, doc)
    job_id = store.create_job(media["id"])
    run_job = functools.partial(handler_fixed.run_job, policy=handler_fixed.Policy(retry_backoff=0.01))
    run_job(job_id, store, provider)
    return store.get_media(media["id"])


def test_a_clear_image_is_published_without_a_paid_call(store, provider, mock):
    media = run(store, provider, {"type": "image", "source": "upload", "frames": [frame(**SCENERY)]})
    assert media["status"] == "published"
    assert mock.get("/_invoice").json()["billed_frames"] == 0
    assert mock.get("/_stats").json()["calls"] == {}


def sixty_second_video():
    """20 s of scenery, 20 s of two adults talking, 20 s of the same adults explicit (skin varies a little)."""
    scenery = [frame(**SCENERY, phash=near("1111111111111111", i % 3), scene_change=(i == 0)) for i in range(20)]
    talking = [frame(ages=(34, 31), phash=near("c3a1f0e29b7d4410", i % 5), scene_change=(i == 0)) for i in range(20)]
    explicit = [frame(skin_ratio=0.84 + (i % 3) * 0.01, ages=(33, 30), phash=near("9be2047ad1c35f08", i % 4),
                      scene_change=(i == 0)) for i in range(20)]
    return video(scenery + talking + explicit)


@pytest.mark.parametrize("workspace,expected", [("ws_verified", "published"), ("ws_unverified", "blocked")])
def test_a_sixty_second_video_sends_two_frames_of_sixty(store, provider, mock, workspace, expected):
    doc = sixty_second_video()
    assert plan(doc["frames"]).summary() == {"frames": 60, "clear": 20, "sent": 2, "shared": 38}
    media = run(store, provider, doc, workspace)
    assert media["status"] == expected
    assert mock.get("/_invoice").json()["billed_frames"] == 2
    assert mock.get("/_stats").json()["calls"] == {media["id"]: 1}
