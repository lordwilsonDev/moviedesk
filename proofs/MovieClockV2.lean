namespace MovieClock

-- Original claim: the audio for one second at 24 fps and 2000 samples per frame
-- is exactly 48000 samples.
theorem exactClock (seconds : Nat) :
    (seconds * 24) * 2000 = seconds * 48000 := by
  rw [Nat.mul_assoc]

-- Rewritten joinFrames claim (draft for human review).
-- Joining a seconds and b seconds of frames must equal the sum of their
-- 48000 Hz sample counts. This ties frame joins to 24 fps and 48000 Hz
-- arithmetic, so the constants 24, 2000 and 48000 are no longer free.
theorem joinFrames (a b : Nat) :
    ((a + b) * 24) * 2000 = a * 48000 + b * 48000 := by
  rw [Nat.add_mul, Nat.add_mul, Nat.mul_assoc, Nat.mul_assoc]

theorem featureFrames : 3600 * 24 = (86400 : Nat) := by decide

-- Concrete witness (non-vacuity): a realistic 60 s + 30 s join of two
-- segments. The constants satisfy the claims on non-trivial inputs.
example : ((60 + 30) * 24) * 2000 = 60 * 48000 + 30 * 48000 :=
  joinFrames 60 30

example : (60 * 24) * 2000 = 60 * 48000 :=
  exactClock 60

example : 3600 * 24 = 86400 ∧ (60 * 24) = 1440 ∧ ((60 + 30) * 24) = 2160 := by
  decide

end MovieClock
