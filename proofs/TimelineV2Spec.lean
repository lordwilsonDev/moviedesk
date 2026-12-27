/- Timeline v2 — decoder state-transition semantics and invariants.

   Scope: this file formalizes the instruction-level transition system of the
   binary Timeline v2 format (timeline_v2/spec.md): strictly increasing frame
   counter, segment reference bounds, non-zero provenance hash, achievable
   quality bound, and canonical edit-delta encoding. It also proves five
   malformed instruction sequences are rejected. Byte-level header, length and
   SHA-256 checks are implemented and tested in codec.py and codec.rs.
-/
namespace TimelineV2

def MAX_SEGMENTS : Nat := 1000000
def MAX_INSTRUCTIONS : Nat := 1000000
def MIN_QUALITY : Nat := 50
def MAX_QUALITY : Nat := 100

structure EditDelta where
  tag : Nat
  a : Nat
  b : Nat
  deriving DecidableEq, Repr

structure Instr where
  frameId : Nat
  segmentRef : Nat
  specializationTag : Nat
  provenanceHash : List Nat
  qualityBound : Nat
  edit : EditDelta
  deriving DecidableEq, Repr

def editOk (e : EditDelta) : Bool :=
  match e.tag with
  | 0 => e.a == 0 && e.b == 0
  | 1 => decide (e.a ≤ 4294967295) && e.b == 0
  | 2 => decide (e.a ≤ 4294967295) && decide (e.b ≤ 4294967295) && decide (e.a < e.b)
  | 3 => e.a == 0 && e.b == 0
  | _ => false

def hashOk (h : List Nat) : Bool :=
  h.length == 32 &&
  h.all (fun b => decide (b < 256)) &&
  h.any (fun b => decide (b != 0))

def qualityOk (q : Nat) : Bool :=
  q == 0 || (decide (MIN_QUALITY ≤ q) && decide (q ≤ MAX_QUALITY))

def fieldsOk (segmentCount : Nat) (i : Instr) : Bool :=
  decide (i.segmentRef < segmentCount) &&
  decide (i.specializationTag ≤ 65535) &&
  hashOk i.provenanceHash &&
  qualityOk i.qualityBound &&
  editOk i.edit

structure State where
  segmentCount : Nat
  nextFrameId : Nat
  count : Nat
  deriving DecidableEq, Repr

def instrOk (s : State) (i : Instr) : Bool :=
  (i.frameId == s.nextFrameId) && fieldsOk s.segmentCount i

def step (s : State) (i : Instr) : Option State :=
  if instrOk s i then
    some { segmentCount := s.segmentCount, nextFrameId := i.frameId + 1, count := s.count + 1 }
  else none

def decodeFrom (s : State) : List Instr → Option State
  | [] => some s
  | i :: rest =>
      match step s i with
      | none => none
      | some s' => decodeFrom s' rest

def initialState (segmentCount : Nat) : State :=
  { segmentCount := segmentCount, nextFrameId := 0, count := 0 }

def decode (segmentCount : Nat) : List Instr → Option State
  | [] => none
  | xs@(_ :: _) => decodeFrom (initialState segmentCount) xs

/-! ### Main soundness theorem -/

theorem fieldsOk_parts {n : Nat} {i : Instr} (h : fieldsOk n i = true) :
    i.segmentRef < n ∧ i.specializationTag ≤ 65535 ∧
    hashOk i.provenanceHash = true ∧ qualityOk i.qualityBound = true ∧
    editOk i.edit = true := by
  unfold fieldsOk at h
  simp only [Bool.and_eq_true] at h
  exact ⟨of_decide_eq_true h.1.1.1.1, of_decide_eq_true h.1.1.1.2, h.1.1.2, h.1.2, h.2⟩

theorem step_some {s : State} {i : Instr} {s' : State}
    (h : step s i = some s') :
    instrOk s i = true ∧
    s'.segmentCount = s.segmentCount ∧
    s'.nextFrameId = i.frameId + 1 ∧
    s'.count = s.count + 1 := by
  unfold step at h
  split at h
  · rename_i hok
    injection h with heq
    subst heq
    exact ⟨hok, rfl, rfl, rfl⟩
  · simp at h

theorem instrOk_parts {s : State} {i : Instr} (h : instrOk s i = true) :
    i.frameId = s.nextFrameId ∧ fieldsOk s.segmentCount i = true := by
  unfold instrOk at h
  simp only [Bool.and_eq_true] at h
  exact ⟨by simpa using h.1, h.2⟩

theorem decodeFrom_sound (s : State) (xs : List Instr) (s' : State)
    (h : decodeFrom s xs = some s') :
    s'.segmentCount = s.segmentCount ∧
    s'.nextFrameId = s.nextFrameId + xs.length ∧
    s'.count = s.count + xs.length ∧
    xs.map Instr.frameId = List.range' s.nextFrameId xs.length ∧
    (∀ i ∈ xs, fieldsOk s.segmentCount i = true) := by
  induction xs generalizing s with
  | nil =>
      simp [decodeFrom] at h
      subst h
      simp
  | cons x rest ih =>
      simp only [decodeFrom] at h
      cases hs : step s x with
      | none =>
          rw [hs] at h
          simp at h
      | some s1 =>
          rw [hs] at h
          have hstep := step_some hs
          have hok := instrOk_parts hstep.1
          have hf := fieldsOk_parts hok.2
          have hrec := ih s1 h
          refine ⟨hrec.1.trans hstep.2.1, ?_, ?_, ?_, ?_⟩
          · rw [hrec.2.1, hstep.2.2.1, hok.1]
            simp only [List.length_cons]
            omega
          · rw [hrec.2.2.1, hstep.2.2.2]
            simp only [List.length_cons]
            omega
          · rw [List.map_cons, hrec.2.2.2.1, hstep.2.2.1, hok.1]
            simp [List.range'_succ]
          · intro i hi
            cases hi with
            | head => exact hok.2
            | tail _ _ => simpa [hstep.2.1] using hrec.2.2.2.2 i (by assumption)

theorem decode_sound (segmentCount : Nat) (xs : List Instr) (s' : State)
    (h : decode segmentCount xs = some s') :
    s'.segmentCount = segmentCount ∧
    s'.count = xs.length ∧
    s'.nextFrameId = xs.length ∧
    xs.map Instr.frameId = List.range' 0 xs.length ∧
    (∀ i ∈ xs, i.segmentRef < segmentCount ∧ i.specializationTag ≤ 65535 ∧
      hashOk i.provenanceHash = true ∧ qualityOk i.qualityBound = true ∧
      editOk i.edit = true) := by
  cases xs with
  | nil => simp [decode] at h
  | cons x rest =>
      simp only [decode] at h
      have hrec := decodeFrom_sound (initialState segmentCount) (x :: rest) s' h
      refine ⟨hrec.1, ?_, ?_, ?_, ?_⟩
      · simpa [initialState] using hrec.2.2.1
      · simpa [initialState] using hrec.2.1
      · simpa [initialState] using hrec.2.2.2.1
      · intro i hi
        exact fieldsOk_parts (hrec.2.2.2.2 i hi)

/-! ### Concrete witness (non-vacuity) and malformed-input controls -/

def h32 : List Nat := List.replicate 32 7

def good (id ref q : Nat) : Instr :=
  { frameId := id, segmentRef := ref, specializationTag := 0,
    provenanceHash := h32, qualityBound := q,
    edit := { tag := 0, a := 0, b := 0 } }

-- A valid two-instruction timeline decodes.
example : decode 3 [good 0 0 0, good 1 2 100] =
    some { segmentCount := 3, nextFrameId := 2, count := 2 } := by decide

-- Control 2: out-of-range segment_ref.
example : decode 3 [good 0 3 0] = none := by decide

-- Control 3: zeroed provenance_hash.
example : decode 3 [{ good 0 0 0 with provenanceHash := List.replicate 32 0 }] = none := by decide

-- Control 4: impossible quality_bound (25 < achievable minimum 50, not 0).
example : decode 3 [good 0 0 25] = none := by decide

-- Control 5: duplicate frame_id.
example : decode 3 [good 0 0 0, good 0 1 0] = none := by decide

-- Control 5b: gapped frame_id.
example : decode 3 [good 0 0 0, good 2 1 0] = none := by decide

-- Control 5c: first frame_id must be 0.
example : decode 3 [good 1 0 0] = none := by decide

end TimelineV2
