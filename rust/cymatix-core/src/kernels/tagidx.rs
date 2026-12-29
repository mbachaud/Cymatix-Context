//! Tag index sidecar `<db>.tagidx` (EXPERIMENTAL): the tag tiers' postings in a
//! memory-mapped file instead of SQLite.
//!
//! On ERB c580 (5.15M chunks) a query's two tag tiers read 1-2M postings out of
//! `promoter_index` and turn every `gene_id` into a `String`. The sidecar holds:
//!
//! * the `gene_id` table, sorted (byte order = SQLite BINARY), so a document
//!   number's order is its `gene_id` order;
//! * the sorted tag dictionary (binary search for exact tags and prefix ranges);
//! * each tag's postings as `u32` document numbers, ascending, duplicates kept
//!   (`promoter_index` multiplicity counts in both tiers).
//!
//! Exactness: the readers feed the same scoring code as the SQL scans
//! (`tags::score_exact_and_lex`) and reproduce the prefix tier's
//! `GROUP BY gene_id` order, so the output is identical while the sidecar
//! matches the store. The store tracks that with `tagidx_state(gen, dirty)`:
//! the build runs inside one read transaction that must see `(gen, 0)`, the
//! file carries `gen`, triggers set `dirty` on any postings or genes write, and
//! callers pass the `gen` they expect (a mismatch is an error, never a read).
//!
//! File layout (little-endian), all sections 8-byte aligned:
//! header (128 B) | doc_off u64[n_docs+1] | doc_bytes | tag_off u64[n_tags+1] |
//! tag_bytes | post_off u64[n_tags+1] | postings u32[n_postings]
//! `open` validates every offset, ordering and posting before any read.

use std::collections::HashMap;
use std::fs::File;
use std::io::{BufWriter, Write};
use std::sync::{Arc, Mutex, OnceLock};

use memmap2::Mmap;
use rusqlite::types::ValueRef;
use rusqlite::{Connection, OpenFlags};

use crate::kernels::tags::{score_exact_and_lex, ExactAndLexResult};

const MAGIC: &[u8; 8] = b"CYTAGIX1";
const VERSION: u32 = 1;
const HEADER_LEN: usize = 128;

#[derive(Debug, Clone, PartialEq)]
pub struct BuildStats {
    pub n_docs: u64,
    pub n_tags: u64,
    pub n_postings: u64,
    /// Postings skipped at build: NULL gene_id or no `genes` row (orphans).
    pub n_skipped: u64,
    pub bytes: u64,
}

fn pad8(w: &mut impl Write, written: &mut u64) -> std::io::Result<()> {
    let pad = (8 - (*written % 8)) % 8;
    if pad > 0 {
        w.write_all(&[0u8; 8][..pad as usize])?;
        *written += pad;
    }
    Ok(())
}

fn text_of(v: ValueRef<'_>, what: &str) -> Result<Option<String>, String> {
    match v {
        ValueRef::Null => Ok(None),
        ValueRef::Text(b) => std::str::from_utf8(b)
            .map(|s| Some(s.to_string()))
            .map_err(|e| format!("{what}: invalid UTF-8: {e}")),
        _ => Err(format!("{what}: non-text value; the tag index needs TEXT")),
    }
}

/// Build the sidecar for `db_path` at `out_path`. The store's `tagidx_state`
/// must read `(expected_gen, 0)` inside the build's read transaction, so the
/// file describes exactly the state stamped with `expected_gen`.
pub fn build(db_path: &str, out_path: &str, expected_gen: i64) -> Result<BuildStats, String> {
    let conn = Connection::open_with_flags(
        db_path,
        OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
    )
    .map_err(|e| e.to_string())?;
    conn.busy_timeout(std::time::Duration::from_secs(30))
        .map_err(|e| e.to_string())?;
    conn.execute_batch("BEGIN").map_err(|e| e.to_string())?;
    let res = build_in_txn(&conn, out_path, expected_gen);
    let _ = conn.execute_batch("COMMIT");
    res
}

fn build_in_txn(
    conn: &Connection,
    out_path: &str,
    expected_gen: i64,
) -> Result<BuildStats, String> {
    let (gen, dirty): (i64, i64) = conn
        .query_row(
            "SELECT gen, dirty FROM tagidx_state WHERE id = 0",
            [],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .map_err(|e| format!("tagidx_state unreadable: {e}"))?;
    if gen != expected_gen || dirty != 0 {
        return Err(format!(
            "store changed: tagidx_state is (gen {gen}, dirty {dirty}), expected (gen {expected_gen}, dirty 0)"
        ));
    }

    // Documents, gene_id ascending (BINARY = byte order).
    let mut docs: Vec<String> = Vec::new();
    {
        let mut stmt = conn
            .prepare("SELECT gene_id FROM genes ORDER BY gene_id")
            .map_err(|e| e.to_string())?;
        let mut rows = stmt.query([]).map_err(|e| e.to_string())?;
        while let Some(r) = rows.next().map_err(|e| e.to_string())? {
            let gid = text_of(r.get_ref(0).map_err(|e| e.to_string())?, "genes.gene_id")?
                .ok_or("genes.gene_id is NULL")?;
            if let Some(prev) = docs.last() {
                if prev.as_bytes() >= gid.as_bytes() {
                    return Err("genes.gene_id not strictly ascending".into());
                }
            }
            docs.push(gid);
        }
    }
    if docs.len() >= u32::MAX as usize {
        return Err("too many documents for a u32 tag index".into());
    }
    let ord: HashMap<&str, u32> = docs
        .iter()
        .enumerate()
        .map(|(i, g)| (g.as_str(), i as u32))
        .collect();

    // Postings grouped by tag, gene_id ascending within a tag.
    let mut tags: Vec<String> = Vec::new();
    let mut post_off: Vec<u64> = vec![0];
    let mut postings: Vec<u32> = Vec::new();
    let mut n_skipped: u64 = 0;
    {
        let mut stmt = conn
            .prepare(
                "SELECT tag_value, gene_id FROM promoter_index \
                 WHERE tag_value IS NOT NULL ORDER BY tag_value, gene_id",
            )
            .map_err(|e| e.to_string())?;
        let mut rows = stmt.query([]).map_err(|e| e.to_string())?;
        let mut cur: Option<String> = None;
        let mut last_ord: Option<u32> = None;
        while let Some(r) = rows.next().map_err(|e| e.to_string())? {
            let tv = text_of(
                r.get_ref(0).map_err(|e| e.to_string())?,
                "promoter_index.tag_value",
            )?
            .ok_or("NULL tag_value past the IS NOT NULL filter")?;
            let gid = text_of(
                r.get_ref(1).map_err(|e| e.to_string())?,
                "promoter_index.gene_id",
            )?;
            if cur.as_deref() != Some(tv.as_str()) {
                if let Some(prev) = cur.take() {
                    if postings.len() as u64 > *post_off.last().unwrap() {
                        tags.push(prev);
                        post_off.push(postings.len() as u64);
                    }
                }
                if let Some(last) = tags.last() {
                    if last.as_bytes() >= tv.as_bytes() {
                        return Err("tag_value not ascending".into());
                    }
                }
                cur = Some(tv);
                last_ord = None;
            }
            let Some(gid) = gid else {
                n_skipped += 1;
                continue;
            };
            let Some(&o) = ord.get(gid.as_str()) else {
                n_skipped += 1;
                continue;
            };
            if let Some(l) = last_ord {
                if o < l {
                    return Err("postings not in gene_id order".into());
                }
            }
            last_ord = Some(o);
            postings.push(o);
        }
        if let Some(prev) = cur.take() {
            if postings.len() as u64 > *post_off.last().unwrap() {
                tags.push(prev);
                post_off.push(postings.len() as u64);
            }
        }
    }
    drop(ord);

    write_file(
        out_path,
        expected_gen,
        &docs,
        &tags,
        &post_off,
        &postings,
        n_skipped,
    )
}

fn write_file(
    out_path: &str,
    gen: i64,
    docs: &[String],
    tags: &[String],
    post_off: &[u64],
    postings: &[u32],
    n_skipped: u64,
) -> Result<BuildStats, String> {
    let io = |e: std::io::Error| e.to_string();
    let f = File::create(out_path).map_err(io)?;
    let mut w = BufWriter::with_capacity(1 << 22, f);
    let doc_bytes_len: u64 = docs.iter().map(|d| d.len() as u64).sum();
    let tag_bytes_len: u64 = tags.iter().map(|t| t.len() as u64).sum();

    let align = |x: u64| x.div_ceil(8) * 8;
    let doc_off_pos = HEADER_LEN as u64;
    let doc_bytes_pos = doc_off_pos + 8 * (docs.len() as u64 + 1);
    let tag_off_pos = align(doc_bytes_pos + doc_bytes_len);
    let tag_bytes_pos = tag_off_pos + 8 * (tags.len() as u64 + 1);
    let post_off_pos = align(tag_bytes_pos + tag_bytes_len);
    let postings_pos = post_off_pos + 8 * (tags.len() as u64 + 1);
    let total = postings_pos + 4 * postings.len() as u64;

    let mut hdr = [0u8; HEADER_LEN];
    hdr[0..8].copy_from_slice(MAGIC);
    hdr[8..12].copy_from_slice(&VERSION.to_le_bytes());
    hdr[16..24].copy_from_slice(&gen.to_le_bytes());
    let fields = [
        docs.len() as u64,
        tags.len() as u64,
        postings.len() as u64,
        n_skipped,
        doc_off_pos,
        doc_bytes_pos,
        tag_off_pos,
        tag_bytes_pos,
        post_off_pos,
        postings_pos,
        total,
    ];
    for (i, v) in fields.iter().enumerate() {
        hdr[24 + 8 * i..32 + 8 * i].copy_from_slice(&v.to_le_bytes());
    }
    w.write_all(&hdr).map_err(io)?;
    let mut written = HEADER_LEN as u64;

    for strings in [docs, tags] {
        let mut off = 0u64;
        w.write_all(&off.to_le_bytes()).map_err(io)?;
        for s in strings {
            off += s.len() as u64;
            w.write_all(&off.to_le_bytes()).map_err(io)?;
        }
        written += 8 * (strings.len() as u64 + 1);
        for s in strings {
            w.write_all(s.as_bytes()).map_err(io)?;
        }
        written += off;
        pad8(&mut w, &mut written).map_err(io)?;
    }
    for &o in post_off {
        w.write_all(&o.to_le_bytes()).map_err(io)?;
    }
    written += 8 * post_off.len() as u64;
    for &p in postings {
        w.write_all(&p.to_le_bytes()).map_err(io)?;
    }
    written += 4 * postings.len() as u64;
    if written != total {
        return Err(format!("internal: wrote {written} bytes, expected {total}"));
    }
    w.flush().map_err(io)?;
    w.into_inner()
        .map_err(|e| e.to_string())?
        .sync_all()
        .map_err(io)?;
    Ok(BuildStats {
        n_docs: docs.len() as u64,
        n_tags: tags.len() as u64,
        n_postings: postings.len() as u64,
        n_skipped,
        bytes: total,
    })
}

/// A validated, memory-mapped sidecar.
pub struct TagIdx {
    map: Mmap,
    pub gen: i64,
    pub n_docs: usize,
    pub n_tags: usize,
    pub n_postings: usize,
    doc_off_pos: usize,
    doc_bytes_pos: usize,
    tag_off_pos: usize,
    tag_bytes_pos: usize,
    post_off_pos: usize,
    postings_pos: usize,
}

fn rd_u64(b: &[u8], pos: usize) -> u64 {
    u64::from_le_bytes(b[pos..pos + 8].try_into().unwrap())
}

impl TagIdx {
    pub fn open(path: &str) -> Result<TagIdx, String> {
        let f = File::open(path).map_err(|e| format!("{path}: {e}"))?;
        // SAFETY: the sidecar is written to a temp file and renamed into place;
        // it is never modified in place. Every read below is bounds-checked
        // against the validated layout.
        let map = unsafe { Mmap::map(&f) }.map_err(|e| format!("{path}: mmap: {e}"))?;
        let b: &[u8] = &map;
        if b.len() < HEADER_LEN || &b[0..8] != MAGIC {
            return Err(format!("{path}: not a tag index"));
        }
        if u32::from_le_bytes(b[8..12].try_into().unwrap()) != VERSION {
            return Err(format!("{path}: unsupported tag index version"));
        }
        let gen = i64::from_le_bytes(b[16..24].try_into().unwrap());
        let h = |i: usize| rd_u64(b, 24 + 8 * i);
        let (n_docs, n_tags, n_postings) = (h(0), h(1), h(2));
        let (
            doc_off_pos,
            doc_bytes_pos,
            tag_off_pos,
            tag_bytes_pos,
            post_off_pos,
            postings_pos,
            total,
        ) = (h(4), h(5), h(6), h(7), h(8), h(9), h(10));
        let bad = || format!("{path}: corrupt tag index layout");
        if total != b.len() as u64 || n_docs >= u32::MAX as u64 {
            return Err(bad());
        }
        let ck = |pos: u64, len: u64| -> Result<(), String> {
            match pos.checked_add(len) {
                Some(end) if end <= total && pos % 8 == 0 => Ok(()),
                _ => Err(bad()),
            }
        };
        ck(doc_off_pos, 8 * (n_docs + 1))?;
        ck(tag_off_pos, 8 * (n_tags + 1))?;
        ck(post_off_pos, 8 * (n_tags + 1))?;
        if postings_pos.checked_add(4 * n_postings) != Some(total) || postings_pos % 4 != 0 {
            return Err(bad());
        }
        let idx = TagIdx {
            gen,
            n_docs: n_docs as usize,
            n_tags: n_tags as usize,
            n_postings: n_postings as usize,
            doc_off_pos: doc_off_pos as usize,
            doc_bytes_pos: doc_bytes_pos as usize,
            tag_off_pos: tag_off_pos as usize,
            tag_bytes_pos: tag_bytes_pos as usize,
            post_off_pos: post_off_pos as usize,
            postings_pos: postings_pos as usize,
            map,
        };
        idx.validate()
            .map_err(|m| format!("{path}: corrupt tag index: {m}"))?;
        Ok(idx)
    }

    /// Check every offset, UTF-8 string, ordering and posting once, so the
    /// readers can index without failing.
    fn validate(&self) -> Result<(), String> {
        let b: &[u8] = &self.map;
        let check_strings =
            |off_pos: usize, bytes_pos: usize, n: usize, limit: usize| -> Result<(), String> {
                let mut prev: Option<&[u8]> = None;
                let mut last = 0u64;
                if rd_u64(b, off_pos) != 0 {
                    return Err("first offset not 0".into());
                }
                for i in 0..n {
                    let (s, e) = (rd_u64(b, off_pos + 8 * i), rd_u64(b, off_pos + 8 * (i + 1)));
                    if e < s || s < last || bytes_pos as u64 + e > limit as u64 {
                        return Err("string offsets out of order or bounds".into());
                    }
                    last = e;
                    let st = &b[bytes_pos + s as usize..bytes_pos + e as usize];
                    std::str::from_utf8(st).map_err(|_| "invalid UTF-8".to_string())?;
                    if let Some(p) = prev {
                        if p >= st {
                            return Err("strings not strictly ascending".into());
                        }
                    }
                    prev = Some(st);
                }
                Ok(())
            };
        check_strings(
            self.doc_off_pos,
            self.doc_bytes_pos,
            self.n_docs,
            self.tag_off_pos,
        )?;
        check_strings(
            self.tag_off_pos,
            self.tag_bytes_pos,
            self.n_tags,
            self.post_off_pos,
        )?;
        if rd_u64(b, self.post_off_pos) != 0
            || rd_u64(b, self.post_off_pos + 8 * self.n_tags) != self.n_postings as u64
        {
            return Err("posting offsets do not span the postings".into());
        }
        for t in 0..self.n_tags {
            let (s, e) = (
                rd_u64(b, self.post_off_pos + 8 * t),
                rd_u64(b, self.post_off_pos + 8 * (t + 1)),
            );
            if e <= s || e > self.n_postings as u64 {
                return Err("posting offsets out of order".into());
            }
            let mut prev = 0u32;
            for (k, o) in self.postings_raw(s as usize, e as usize).enumerate() {
                if o as usize >= self.n_docs || (k > 0 && o < prev) {
                    return Err("posting out of range or not ascending".into());
                }
                prev = o;
            }
        }
        Ok(())
    }

    fn postings_raw(&self, s: usize, e: usize) -> impl Iterator<Item = u32> + '_ {
        self.map[self.postings_pos + 4 * s..self.postings_pos + 4 * e]
            .chunks_exact(4)
            .map(|c| u32::from_le_bytes(c.try_into().unwrap()))
    }

    fn string(&self, off_pos: usize, bytes_pos: usize, i: usize) -> &[u8] {
        let s = rd_u64(&self.map, off_pos + 8 * i) as usize;
        let e = rd_u64(&self.map, off_pos + 8 * (i + 1)) as usize;
        &self.map[bytes_pos + s..bytes_pos + e]
    }

    pub fn doc(&self, i: usize) -> &str {
        std::str::from_utf8(self.string(self.doc_off_pos, self.doc_bytes_pos, i)).unwrap_or("")
    }

    fn tag(&self, i: usize) -> &[u8] {
        self.string(self.tag_off_pos, self.tag_bytes_pos, i)
    }

    /// First tag index whose bytes are >= `key`.
    fn lower_bound(&self, key: &[u8]) -> usize {
        let (mut lo, mut hi) = (0usize, self.n_tags);
        while lo < hi {
            let mid = lo + (hi - lo) / 2;
            if self.tag(mid) < key {
                lo = mid + 1;
            } else {
                hi = mid;
            }
        }
        lo
    }

    fn find_tag(&self, key: &[u8]) -> Option<usize> {
        let i = self.lower_bound(key);
        (i < self.n_tags && self.tag(i) == key).then_some(i)
    }

    pub fn postings(&self, t: usize) -> impl Iterator<Item = u32> + '_ {
        let s = rd_u64(&self.map, self.post_off_pos + 8 * t) as usize;
        let e = rd_u64(&self.map, self.post_off_pos + 8 * (t + 1)) as usize;
        self.postings_raw(s, e)
    }

    /// Document number of `gene_id`, if the sidecar has it.
    pub fn find_doc(&self, gene_id: &str) -> Option<u32> {
        let key = gene_id.as_bytes();
        let (mut lo, mut hi) = (0usize, self.n_docs);
        while lo < hi {
            let mid = lo + (hi - lo) / 2;
            match self
                .string(self.doc_off_pos, self.doc_bytes_pos, mid)
                .cmp(key)
            {
                std::cmp::Ordering::Less => lo = mid + 1,
                std::cmp::Ordering::Greater => hi = mid,
                std::cmp::Ordering::Equal => return Some(mid as u32),
            }
        }
        None
    }

    fn named(&self, pairs: Vec<(u32, f64)>) -> Vec<(String, f64)> {
        pairs
            .into_iter()
            .map(|(o, s)| (self.doc(o as usize).to_string(), s))
            .collect()
    }

    /// Tier 1 (tag_exact) + lex_anchor, identical to `tags::tag_exact_and_lex`
    /// with `skip_validation` on a store this sidecar matches.
    #[allow(clippy::too_many_arguments)]
    pub fn exact_and_lex(
        &self,
        query_terms: &[String],
        tag_exact_weight: f64,
        lex_anchor_weight: f64,
        total_genes_est: usize,
        tag_idf_enabled: bool,
        tag_df_cap: f64,
        exclude: &[String],
    ) -> ExactAndLexResult {
        let (te, la) = self.exact_and_lex_ord(
            query_terms,
            tag_exact_weight,
            lex_anchor_weight,
            total_genes_est,
            tag_idf_enabled,
            tag_df_cap,
            exclude,
        );
        ExactAndLexResult {
            tag_exact: self.named(te),
            lex_anchor: self.named(la),
        }
    }

    /// `exact_and_lex` with document numbers instead of gene_id strings (same
    /// rows, same order). `exclude`: the store snapshot's cold documents; they
    /// stay in the postings and the per-term document counts, exactly as on
    /// the validating path, and are only kept out of the scores.
    #[allow(clippy::too_many_arguments)]
    pub fn exact_and_lex_ord(
        &self,
        query_terms: &[String],
        tag_exact_weight: f64,
        lex_anchor_weight: f64,
        total_genes_est: usize,
        tag_idf_enabled: bool,
        tag_df_cap: f64,
        exclude: &[String],
    ) -> (Vec<(u32, f64)>, Vec<(u32, f64)>) {
        let empty = || (Vec::new(), Vec::new());
        if query_terms.is_empty() {
            return empty();
        }
        let mut uniq_terms: Vec<&str> = query_terms.iter().map(|s| s.as_str()).collect();
        uniq_terms.sort_unstable();
        uniq_terms.dedup();
        let num_uniq_terms = uniq_terms.len();
        let term_to_idx: HashMap<&str, usize> = uniq_terms
            .iter()
            .enumerate()
            .map(|(i, &t)| (t, i))
            .collect();
        let query_term_indices: Vec<usize> = query_terms
            .iter()
            .map(|t| term_to_idx[t.as_str()])
            .collect();
        let tag_of: Vec<Option<usize>> = uniq_terms
            .iter()
            .map(|t| self.find_tag(t.as_bytes()))
            .collect();

        // Union of the terms' documents -> compact ids 0..n in gene_id order
        // (slot holds compact id + 1; 0 = not matched).
        let mut slot: Vec<u32> = vec![0; self.n_docs];
        for t in tag_of.iter().flatten() {
            for o in self.postings(*t) {
                slot[o as usize] = 1;
            }
        }
        let mut sorted_gids: Vec<u32> = Vec::new();
        for (o, s) in slot.iter_mut().enumerate() {
            if *s != 0 {
                sorted_gids.push(o as u32);
                *s = sorted_gids.len() as u32;
            }
        }
        let n_genes = sorted_gids.len();
        if n_genes == 0 {
            return empty();
        }
        let mut postings: Vec<Vec<u32>> = vec![Vec::new(); num_uniq_terms];
        let mut term_df: Vec<usize> = vec![0; num_uniq_terms];
        for (ti, t) in tag_of.iter().enumerate() {
            let Some(t) = t else { continue };
            let lst: Vec<u32> = self.postings(*t).map(|o| slot[o as usize] - 1).collect();
            let mut distinct = 0usize;
            let mut prev: Option<u32> = None;
            for &g in &lst {
                if prev != Some(g) {
                    distinct += 1;
                    prev = Some(g);
                }
            }
            term_df[ti] = distinct;
            postings[ti] = lst;
        }
        let exact_n_genes = if tag_idf_enabled || tag_df_cap > 0.0 {
            self.n_docs
        } else {
            0
        };
        let mut valid = vec![true; n_genes];
        for g in exclude {
            if let Some(o) = self.find_doc(g) {
                let s = slot[o as usize];
                if s != 0 {
                    valid[(s - 1) as usize] = false;
                }
            }
        }
        score_exact_and_lex(
            &valid,
            &sorted_gids,
            &postings,
            &term_df,
            &query_term_indices,
            num_uniq_terms,
            n_genes,
            exact_n_genes,
            tag_exact_weight,
            lex_anchor_weight,
            total_genes_est,
            tag_idf_enabled,
            tag_df_cap,
        )
    }

    /// Tier 2 (tag_prefix), identical to the prefix SQL's rows: per document,
    /// the number of postings whose tag lies in any `[lo, hi)` range (ranges
    /// counted separately, as UNION ALL does), gene_id ascending.
    pub fn prefix(
        &self,
        bounds: &[(String, String)],
        weight: f64,
        exclude: &[String],
    ) -> Vec<(String, f64)> {
        self.named(self.prefix_ord(bounds, weight, exclude))
    }

    /// `prefix` with document numbers instead of gene_id strings. `exclude`
    /// (the snapshot's cold documents) drops those rows, as the validating
    /// join does.
    pub fn prefix_ord(
        &self,
        bounds: &[(String, String)],
        weight: f64,
        exclude: &[String],
    ) -> Vec<(u32, f64)> {
        let mut counts: Vec<u32> = vec![0; self.n_docs];
        let mut any = false;
        for (lo, hi) in bounds {
            let s = self.lower_bound(lo.as_bytes());
            let e = self.lower_bound(hi.as_bytes()).max(s);
            for t in s..e {
                for o in self.postings(t) {
                    counts[o as usize] += 1;
                    any = true;
                }
            }
        }
        for g in exclude {
            if let Some(o) = self.find_doc(g) {
                counts[o as usize] = 0;
            }
        }
        if !any {
            return Vec::new();
        }
        counts
            .iter()
            .enumerate()
            .filter(|(_, &c)| c > 0)
            .map(|(o, &c)| (o as u32, (c as i64 as f64) * weight))
            .collect()
    }
}

fn cache() -> &'static Mutex<HashMap<String, Arc<TagIdx>>> {
    static C: OnceLock<Mutex<HashMap<String, Arc<TagIdx>>>> = OnceLock::new();
    C.get_or_init(|| Mutex::new(HashMap::new()))
}

/// The cached sidecar at `path` if its generation is `expected_gen` (reopened
/// once when the cached copy is older). Any other generation is an error.
pub fn get(path: &str, expected_gen: i64) -> Result<Arc<TagIdx>, String> {
    let mut c = cache().lock().unwrap_or_else(|e| e.into_inner());
    if let Some(idx) = c.get(path) {
        if idx.gen == expected_gen {
            return Ok(idx.clone());
        }
        c.remove(path);
    }
    let idx = Arc::new(TagIdx::open(path)?);
    if idx.gen != expected_gen {
        return Err(format!(
            "{path}: generation {} != expected {expected_gen}",
            idx.gen
        ));
    }
    c.insert(path.to_string(), idx.clone());
    Ok(idx)
}

/// Drop the cached map for `path` (all with None), so the file can be replaced.
pub fn release(path: Option<&str>) {
    let mut c = cache().lock().unwrap_or_else(|e| e.into_inner());
    match path {
        Some(p) => {
            c.remove(p);
        }
        None => c.clear(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::kernels::tags::{tag_exact_and_lex, tag_prefix};
    use rusqlite::types::Value;

    fn make(name: &str) -> (String, String) {
        let dir = std::env::temp_dir();
        let db = dir.join(format!("cymatix_tagidx_{}_{}.db", name, std::process::id()));
        for s in ["", "-wal", "-shm"] {
            let _ = std::fs::remove_file(format!("{}{}", db.display(), s));
        }
        let c = Connection::open(&db).unwrap();
        c.execute_batch(
            "PRAGMA journal_mode=WAL; \
             CREATE TABLE genes (gene_id TEXT PRIMARY KEY, chromatin INTEGER); \
             CREATE TABLE promoter_index (gene_id TEXT, tag_type TEXT, tag_value TEXT); \
             CREATE INDEX idx_promoter_cover ON promoter_index(tag_value, gene_id); \
             CREATE TABLE tagidx_state (id INTEGER PRIMARY KEY, gen INTEGER, dirty INTEGER); \
             INSERT INTO tagidx_state VALUES (0, 3, 0); \
             INSERT INTO genes VALUES ('g2', 0), ('g1', 0), ('g3', 0), ('é9', 0); \
             INSERT INTO promoter_index VALUES \
               ('g2', 'domain', 'alpha'), ('g1', 'domain', 'alpha'), ('g1', 'entity', 'alpha'), \
               ('g3', 'domain', 'alphabet'), ('g2', 'domain', 'alphabet'), \
               ('é9', 'domain', 'beta'), ('g1', 'domain', 'béta'), ('g3', 'domain', 'zeta');",
        )
        .unwrap();
        let idx = format!("{}.tagidx", db.display());
        (db.to_string_lossy().into_owned(), idx)
    }

    fn cleanup(db: &str, idx: &str) {
        release(Some(idx));
        crate::kernels::scan::clear_pool_path(db);
        let _ = std::fs::remove_file(idx);
        for s in ["", "-wal", "-shm"] {
            let _ = std::fs::remove_file(format!("{db}{s}"));
        }
    }

    #[test]
    fn build_then_readers_match_sql_scans() {
        let (db, idx) = make("match");
        let st = build(&db, &idx, 3).unwrap();
        assert_eq!(
            (st.n_docs, st.n_tags, st.n_postings, st.n_skipped),
            (4, 5, 8, 0)
        );
        let ix = get(&idx, 3).unwrap();

        for terms in [
            vec!["alpha", "alphabet"],
            vec!["alpha", "alpha", "zeta", "nope"],
            vec!["béta", "beta"],
        ] {
            let q: Vec<String> = terms.iter().map(|s| s.to_string()).collect();
            let mut uniq = q.clone();
            uniq.sort();
            uniq.dedup();
            let ph = vec!["?"; uniq.len()].join(",");
            let rows_sql =
                format!("SELECT tag_value, gene_id FROM promoter_index WHERE tag_value IN ({ph})");
            let rp: Vec<Value> = uniq.iter().map(|s| Value::Text(s.clone())).collect();
            for (idf, cap) in [(false, 0.0), (true, 0.0), (false, 0.4), (true, 0.4)] {
                let want = tag_exact_and_lex(
                    &db,
                    &rows_sql,
                    &rp,
                    "SELECT g.gene_id FROM genes g WHERE g.chromatin < ? AND g.gene_id IN (",
                    &[Value::Integer(2)],
                    &q,
                    3.0,
                    1.5,
                    100,
                    -2000,
                    2,
                    1,
                    idf,
                    cap,
                    true,
                    &[],
                )
                .unwrap();
                assert_eq!(
                    ix.exact_and_lex(&q, 3.0, 1.5, 100, idf, cap, &[]),
                    want,
                    "{terms:?} {idf} {cap}"
                );
            }
        }

        let prefix_sql = "SELECT gene_id, COUNT(tag_value) AS match_count FROM (\
            SELECT gene_id, tag_value FROM promoter_index WHERE tag_value >= ? AND tag_value < ? \
            UNION ALL SELECT gene_id, tag_value FROM promoter_index WHERE tag_value >= ? AND tag_value < ?) \
            GROUP BY gene_id";
        for (a, b) in [
            (("alph", "alpi"), ("alph", "alpi")),
            (("b", "c"), ("z", "{")),
            (("x", "y"), ("é", "ê")),
        ] {
            let p = vec![
                Value::Text(a.0.into()),
                Value::Text(a.1.into()),
                Value::Text(b.0.into()),
                Value::Text(b.1.into()),
            ];
            let want = tag_prefix(&db, prefix_sql, &p, 1.5, -2000).unwrap();
            let bounds = vec![
                (a.0.to_string(), a.1.to_string()),
                (b.0.to_string(), b.1.to_string()),
            ];
            assert_eq!(ix.prefix(&bounds, 1.5, &[]), want, "{a:?} {b:?}");
        }
        drop(ix);
        cleanup(&db, &idx);
    }

    #[test]
    fn ord_tiers_match_their_string_twins() {
        use crate::kernels::tier::{union_len_tiers, LazyRrf, Tier};

        let (db, idx) = make("ordtier");
        build(&db, &idx, 3).unwrap();
        let ix = get(&idx, 3).unwrap();
        let q: Vec<String> = ["alpha", "alphabet", "beta", "zeta", "alpha"]
            .iter()
            .map(|s| s.to_string())
            .collect();
        let (te, la) = ix.exact_and_lex_ord(&q, 3.0, 1.5, 100, false, 0.0, &[]);
        let pre = ix.prefix_ord(
            &[
                ("a".into(), "b".into()),
                ("b".into(), "c".into()),
                ("z".into(), "{".into()),
            ],
            1.5,
            &[],
        );
        let ords: Vec<Tier> = [te, la, pre]
            .into_iter()
            .map(|p| Tier::Ord {
                idx: ix.clone(),
                pairs: Arc::new(p),
            })
            .collect();
        let strs: Vec<Tier> = ords.iter().map(|t| Tier::Str(t.to_pairs())).collect();
        // A string tier with ids the sidecar has and one it does not, plus ties.
        let extra = Tier::Str(Arc::new(vec![
            ("g3".into(), 1.5),
            ("not_in_idx".into(), 1.5),
            ("g1".into(), 9.0),
            ("é9".into(), 1.5),
        ]));
        let targets: Vec<String> = ["g1", "g2", "g3", "é9", "not_in_idx", "missing", "g1"]
            .iter()
            .map(|s| s.to_string())
            .collect();
        for (k, top, min) in [(20, 0, 0.0), (60, 2, 0.0), (20, 0, 2.0)] {
            let (mut a, mut b) = (LazyRrf::new(k, top, min), LazyRrf::new(k, top, min));
            for (w, (o, s)) in [3.0, 1.0, 0.7].iter().zip(ords.iter().zip(strs.iter())) {
                a.add(o.clone(), *w).unwrap();
                b.add(s.clone(), *w).unwrap();
            }
            a.add(extra.clone(), 2.0).unwrap();
            b.add(extra.clone(), 2.0).unwrap();
            let (sa, sb) = (a.scores_for_ids(&targets), b.scores_for_ids(&targets));
            assert_eq!(sa.len(), sb.len());
            for ((ga, xa), (gb, xb)) in sa.iter().zip(sb.iter()) {
                assert_eq!(ga, gb);
                assert_eq!(xa.to_bits(), xb.to_bits(), "{ga}");
            }
            assert_eq!(
                a.to_eager().unwrap().top_k(10),
                b.to_eager().unwrap().top_k(10)
            );
        }
        for (o, s) in ords.iter().zip(strs.iter()) {
            assert_eq!(o.kind(), "ord");
            assert_eq!(o.lookup(&targets), s.lookup(&targets));
            assert_eq!(o.to_pairs(), s.to_pairs());
        }
        let mut mixed = ords.clone();
        mixed.push(extra.clone());
        let mut mixed_s = strs.clone();
        mixed_s.push(extra);
        assert_eq!(union_len_tiers(&mixed), union_len_tiers(&mixed_s));
        assert_eq!(union_len_tiers(&mixed), 5);
        drop(ix);
        cleanup(&db, &idx);
    }

    #[test]
    fn build_needs_the_expected_clean_generation() {
        let (db, idx) = make("gen");
        assert!(build(&db, &idx, 4).is_err());
        let c = Connection::open(&db).unwrap();
        c.execute("UPDATE tagidx_state SET dirty = 1", []).unwrap();
        drop(c);
        assert!(build(&db, &idx, 3).is_err());
        cleanup(&db, &idx);
    }

    #[test]
    fn orphans_and_nulls_are_skipped_and_counted() {
        let (db, idx) = make("orphan");
        let c = Connection::open(&db).unwrap();
        c.execute_batch(
            "INSERT INTO promoter_index VALUES ('ghost', 'domain', 'alpha'), (NULL, 'domain', 'beta');",
        )
        .unwrap();
        drop(c);
        let st = build(&db, &idx, 3).unwrap();
        assert_eq!((st.n_postings, st.n_skipped), (8, 2));
        cleanup(&db, &idx);
    }

    #[test]
    fn wrong_generation_and_corrupt_files_are_rejected() {
        let (db, idx) = make("corrupt");
        build(&db, &idx, 3).unwrap();
        assert!(get(&idx, 3).is_ok());
        assert!(get(&idx, 9).is_err());
        release(Some(&idx));
        let mut bytes = std::fs::read(&idx).unwrap();
        let n = bytes.len();
        // Point a posting past n_docs: validation must refuse the file.
        bytes[n - 4..].copy_from_slice(&999u32.to_le_bytes());
        std::fs::write(&idx, &bytes).unwrap();
        assert!(TagIdx::open(&idx).is_err());
        std::fs::write(&idx, &bytes[..200]).unwrap();
        assert!(TagIdx::open(&idx).is_err());
        cleanup(&db, &idx);
    }
}
