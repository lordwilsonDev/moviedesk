// Binary Timeline v2 codec. Ported from the v0.1.1 reference codec.
// std only. Magic MDV2, header 64 bytes, segment entry 32 bytes, record 57 bytes.
use crate::sha256::sha256;

const MAGIC: [u8; 4] = *b"MDV2";
const VERSION: u16 = 2;
const HEADER_LEN: usize = 64;
const SEG_ENTRY_LEN: usize = 32;
const RECORD_LEN: usize = 57;
const MAX_SEGMENTS: u32 = 1_000_000;
const MAX_INSTRUCTIONS: u64 = 1_000_000;
const MIN_Q: u16 = 50;
const MAX_Q: u16 = 100;

const KEEP: u8 = 0;
const REPLACE_AUDIO: u8 = 1;
const CUT_RANGE: u8 = 2;
const REENCODE_CONTAINER: u8 = 3;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Instr {
    pub frame_id: u64,
    pub segment_ref: u32,
    pub specialization_tag: u16,
    pub quality_bound: u16,
    pub provenance_hash: [u8; 32],
    pub edit_tag: u8,
    pub edit_a: u32,
    pub edit_b: u32,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Timeline {
    pub segments: Vec<[u8; 32]>,
    pub instructions: Vec<Instr>,
}

fn rd_u16(b: &[u8], o: usize) -> u16 {
    u16::from_le_bytes([b[o], b[o + 1]])
}
fn rd_u32(b: &[u8], o: usize) -> u32 {
    u32::from_le_bytes([b[o], b[o + 1], b[o + 2], b[o + 3]])
}
fn rd_u64(b: &[u8], o: usize) -> u64 {
    let mut a = [0u8; 8];
    a.copy_from_slice(&b[o..o + 8]);
    u64::from_le_bytes(a)
}

fn check_instruction(
    segment_count: usize,
    index: u64,
    frame_id: u64,
    segment_ref: u32,
    quality_bound: u16,
    provenance_hash: &[u8; 32],
    edit_tag: u8,
    edit_a: u32,
    edit_b: u32,
) -> Result<(), &'static str> {
    if frame_id != index {
        return Err("frame_id_non_monotonic");
    }
    if (segment_ref as usize) >= segment_count {
        return Err("segment_ref_out_of_range");
    }
    if provenance_hash.iter().all(|&x| x == 0) {
        return Err("provenance_hash_zero");
    }
    if !(quality_bound == 0 || (MIN_Q..=MAX_Q).contains(&quality_bound)) {
        return Err("quality_bound_invalid");
    }
    match edit_tag {
        KEEP | REENCODE_CONTAINER => {
            if edit_a != 0 || edit_b != 0 {
                return Err("edit_delta_invalid");
            }
        }
        REPLACE_AUDIO => {
            if edit_b != 0 {
                return Err("edit_delta_invalid");
            }
        }
        CUT_RANGE => {
            if !(edit_a < edit_b) {
                return Err("edit_delta_invalid");
            }
        }
        _ => return Err("edit_delta_invalid"),
    }
    Ok(())
}

pub fn encode(t: &Timeline) -> Result<Vec<u8>, &'static str> {
    if t.segments.len() > MAX_SEGMENTS as usize
        || t.instructions.is_empty()
        || t.instructions.len() > MAX_INSTRUCTIONS as usize
    {
        return Err("count_out_of_range");
    }
    let seg_count = t.segments.len() as u32;
    let mut payload = Vec::new();
    for h in &t.segments {
        if h.iter().all(|&x| x == 0) {
            return Err("segment_provenance_zero");
        }
        payload.extend_from_slice(h);
    }
    for (i, ins) in t.instructions.iter().enumerate() {
        check_instruction(
            seg_count as usize,
            i as u64,
            ins.frame_id,
            ins.segment_ref,
            ins.quality_bound,
            &ins.provenance_hash,
            ins.edit_tag,
            ins.edit_a,
            ins.edit_b,
        )?;
        payload.extend_from_slice(&ins.frame_id.to_le_bytes());
        payload.extend_from_slice(&ins.segment_ref.to_le_bytes());
        payload.extend_from_slice(&ins.specialization_tag.to_le_bytes());
        payload.extend_from_slice(&ins.quality_bound.to_le_bytes());
        payload.extend_from_slice(&ins.provenance_hash);
        payload.push(ins.edit_tag);
        payload.extend_from_slice(&ins.edit_a.to_le_bytes());
        payload.extend_from_slice(&ins.edit_b.to_le_bytes());
    }
    let digest = sha256(&payload);
    let mut out = Vec::with_capacity(HEADER_LEN + payload.len());
    out.extend_from_slice(&MAGIC);
    out.extend_from_slice(&VERSION.to_le_bytes());
    out.extend_from_slice(&(HEADER_LEN as u16).to_le_bytes());
    out.extend_from_slice(&seg_count.to_le_bytes());
    out.extend_from_slice(&(t.instructions.len() as u64).to_le_bytes());
    out.extend_from_slice(&(payload.len() as u64).to_le_bytes());
    out.extend_from_slice(&digest);
    out.extend_from_slice(&0u32.to_le_bytes());
    out.extend_from_slice(&payload);
    Ok(out)
}

pub fn decode(data: &[u8]) -> Result<Timeline, &'static str> {
    if data.len() < HEADER_LEN {
        return Err("truncated_header");
    }
    if data[0..4] != MAGIC {
        return Err("bad_magic");
    }
    if rd_u16(data, 4) != VERSION {
        return Err("bad_version");
    }
    if rd_u16(data, 6) as usize != HEADER_LEN {
        return Err("bad_header_len");
    }
    let segment_count = rd_u32(data, 8);
    let instruction_count = rd_u64(data, 12);
    let payload_len = rd_u64(data, 20);
    let digest = &data[28..60];
    if rd_u32(data, 60) != 0 {
        return Err("reserved_nonzero");
    }
    if segment_count > MAX_SEGMENTS {
        return Err("count_out_of_range");
    }
    if instruction_count < 1 || instruction_count > MAX_INSTRUCTIONS {
        return Err("count_out_of_range");
    }
    let expected = (SEG_ENTRY_LEN as u64) * (segment_count as u64)
        + (RECORD_LEN as u64) * instruction_count;
    if payload_len != expected {
        return Err("payload_length_mismatch");
    }
    if (data.len() - HEADER_LEN) as u64 != payload_len {
        return Err("truncated_or_trailing_bytes");
    }
    let payload = &data[HEADER_LEN..];
    if sha256(payload) != digest {
        return Err("payload_hash_mismatch");
    }
    let mut segments = Vec::with_capacity(segment_count as usize);
    let mut off = 0usize;
    for _ in 0..segment_count {
        let mut h = [0u8; 32];
        h.copy_from_slice(&payload[off..off + SEG_ENTRY_LEN]);
        if h.iter().all(|&x| x == 0) {
            return Err("segment_provenance_zero");
        }
        segments.push(h);
        off += SEG_ENTRY_LEN;
    }
    let mut instructions = Vec::with_capacity(instruction_count as usize);
    for index in 0..instruction_count {
        let frame_id = rd_u64(payload, off);
        let segment_ref = rd_u32(payload, off + 8);
        let specialization_tag = rd_u16(payload, off + 12);
        let quality_bound = rd_u16(payload, off + 14);
        let mut provenance_hash = [0u8; 32];
        provenance_hash.copy_from_slice(&payload[off + 16..off + 48]);
        let edit_tag = payload[off + 48];
        let edit_a = rd_u32(payload, off + 49);
        let edit_b = rd_u32(payload, off + 53);
        check_instruction(
            segment_count as usize,
            index,
            frame_id,
            segment_ref,
            quality_bound,
            &provenance_hash,
            edit_tag,
            edit_a,
            edit_b,
        )?;
        instructions.push(Instr {
            frame_id,
            segment_ref,
            specialization_tag,
            quality_bound,
            provenance_hash,
            edit_tag,
            edit_a,
            edit_b,
        });
        off += RECORD_LEN;
    }
    Ok(Timeline {
        segments,
        instructions,
    })
}

pub fn sample_timeline() -> Timeline {
    let a = sha256(b"moviedesk-demo-plate-a");
    let b = sha256(b"moviedesk-demo-plate-b");
    let segments = vec![a, b];
    let instructions = (0..96u64)
        .map(|frame_id| {
            let segment_ref = if frame_id < 48 { 0 } else { 1 };
            Instr {
                frame_id,
                segment_ref,
                specialization_tag: 1,
                quality_bound: 0,
                provenance_hash: segments[segment_ref as usize],
                edit_tag: KEEP,
                edit_a: 0,
                edit_b: 0,
            }
        })
        .collect();
    Timeline {
        segments,
        instructions,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn roundtrip_and_negative_controls() {
        let t = sample_timeline();
        let bytes = match encode(&t) {
            Ok(b) => b,
            Err(e) => panic!("encode failed: {e}"),
        };
        let decoded = match decode(&bytes) {
            Ok(d) => d,
            Err(e) => panic!("decode failed: {e}"),
        };
        assert_eq!(t, decoded);
        let mut bad = bytes.clone();
        bad.truncate(40);
        assert_eq!(decode(&bad), Err("truncated_header"));
        let mut corrupt = bytes.clone();
        let last = corrupt.len() - 1;
        corrupt[last] ^= 0x01;
        assert_eq!(decode(&corrupt), Err("payload_hash_mismatch"));
        let mut magic = bytes;
        magic[0] = b'X';
        assert_eq!(decode(&magic), Err("bad_magic"));
    }
}
