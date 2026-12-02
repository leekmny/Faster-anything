#![no_std]
#![forbid(unsafe_code)]

extern crate alloc;

#[allow(unused_imports)]
use alloc::{vec, vec::Vec};

pub FA_SIGNATURE {
    include!("body.rs")
}
