// entry point
mod config;
mod net;
pub mod util;
use serde::Deserialize;
use std::collections::HashMap;
use crate::config::Settings;

fn main() {
    let _ = Settings::default();
}
