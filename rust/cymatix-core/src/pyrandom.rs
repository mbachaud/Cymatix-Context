//! `random.Random(seed)`: MT19937, seeded and sampled the way Python does.

const N: usize = 624;
const M: usize = 397;

pub struct PyRandom {
    state: [u32; N],
    next: usize,
}

impl PyRandom {
    /// `random.Random(seed)` for a whole number that is not negative.
    pub fn new(seed: u64) -> Self {
        // Python splits the number into 32-bit words, lowest first, and
        // always passes at least one.
        let words = [seed as u32, (seed >> 32) as u32];
        let key = if words[1] == 0 {
            &words[..1]
        } else {
            &words[..]
        };
        let mut rng = Self::from_word(19_650_218);
        rng.mix_in(key);
        rng
    }

    /// `init_genrand`
    fn from_word(word: u32) -> Self {
        let mut state = [0u32; N];
        state[0] = word;
        for i in 1..N {
            let last = state[i - 1];
            state[i] = 1_812_433_253u32
                .wrapping_mul(last ^ (last >> 30))
                .wrapping_add(i as u32);
        }
        Self { state, next: N }
    }

    /// `init_by_array`
    fn mix_in(&mut self, key: &[u32]) {
        let s = &mut self.state;
        let (mut i, mut j) = (1, 0);
        for _ in 0..N.max(key.len()) {
            let last = s[i - 1];
            s[i] = (s[i] ^ (last ^ (last >> 30)).wrapping_mul(1_664_525))
                .wrapping_add(key[j])
                .wrapping_add(j as u32);
            i += 1;
            j = (j + 1) % key.len();
            if i >= N {
                s[0] = s[N - 1];
                i = 1;
            }
        }
        for _ in 0..N - 1 {
            let last = s[i - 1];
            s[i] =
                (s[i] ^ (last ^ (last >> 30)).wrapping_mul(1_566_083_941)).wrapping_sub(i as u32);
            i += 1;
            if i >= N {
                s[0] = s[N - 1];
                i = 1;
            }
        }
        s[0] = 0x8000_0000;
    }

    fn refill(&mut self) {
        let s = &mut self.state;
        for i in 0..N {
            let y = (s[i] & 0x8000_0000) | (s[(i + 1) % N] & 0x7fff_ffff);
            let odd = if y & 1 == 1 { 0x9908_b0df } else { 0 };
            s[i] = s[(i + M) % N] ^ (y >> 1) ^ odd;
        }
        self.next = 0;
    }

    fn next_u32(&mut self) -> u32 {
        if self.next >= N {
            self.refill();
        }
        let mut y = self.state[self.next];
        self.next += 1;
        y ^= y >> 11;
        y ^= (y << 7) & 0x9d2c_5680;
        y ^= (y << 15) & 0xefc6_0000;
        y ^ (y >> 18)
    }

    /// The index `random.choice` picks from a list of `len` items. It draws
    /// as many bits as `len` needs and tries again while they are too large.
    ///
    /// Panics when `len` is 0 (Python raises) or does not fit in 32 bits.
    pub fn choice_index(&mut self, len: usize) -> usize {
        let len = u32::try_from(len).expect("a list this long is not sampled");
        assert!(len > 0, "cannot choose from an empty list");
        let bits = u32::BITS - len.leading_zeros();
        loop {
            let drawn = self.next_u32() >> (u32::BITS - bits);
            if drawn < len {
                return drawn as usize;
            }
        }
    }
}
