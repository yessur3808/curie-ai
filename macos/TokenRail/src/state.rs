use crate::{
    model::*,
    usage::{Usage, valid_name},
};

#[derive(Clone, Copy, Default, PartialEq, Debug)]
pub enum Screen {
    Dot,
    #[default]
    Rail,
    Sidebar,
    Costs,
    Edit(Option<usize>),
}

#[derive(Default)]
pub struct State {
    pub db: Store,
    pub screen: Screen,
    pub hover: Option<usize>,
    pub pin: Option<usize>,
    pub page: usize,
    #[cfg(target_os = "macos")]
    pub detail: bool,
    #[cfg(target_os = "macos")]
    pub error: String,
    pub day: i32,
    pub removals: Vec<String>,
    #[cfg(target_os = "macos")]
    pub confirm: bool,
}

pub const PER_PAGE: usize = 3;

impl State {
    pub fn load(mut db: Store, day: i32) -> Self {
        db.examples(day);
        Self {
            db,
            day,
            ..Self::default()
        }
    }
    pub fn pages(&self) -> usize {
        self.db.models().len().div_ceil(PER_PAGE).max(1)
    }
    pub fn change_page(&mut self, dir: isize) {
        self.page = (self.page as isize + dir).rem_euclid(self.pages() as isize) as usize;
        self.hover = None;
        self.pin = None;
    }
    pub fn visible(&self) -> std::ops::Range<usize> {
        let start = self.page * PER_PAGE;
        start..(start + PER_PAGE).min(self.db.models().len())
    }
    pub fn open(&self) -> Option<usize> {
        self.hover
            .or(self.pin)
            .filter(|i| self.visible().contains(i))
    }
    pub fn hide(&mut self) {
        self.hover = None;
        if self.screen == Screen::Rail && self.pin.is_none() {
            self.screen = Screen::Dot
        }
    }
    pub fn editor(&self, index: Option<usize>) -> Vec<(&'static str, String)> {
        let fresh = Model::new(String::new());
        let m = index.map(|i| &self.db.models()[i]).unwrap_or(&fresh);
        let u = m.days.get(&self.day).copied().unwrap_or_default();
        let mut fields = vec![];
        if self.db.settings.source != Source::Demo {
            if index.is_none() {
                fields.push(("Model ID", m.name.clone()))
            }
            fields.push(("Daily spend limit", m.daily.to_string()));
            fields.push(("Daily token limit", m.token_cap.to_string()));
        }
        for (label, price) in [
            "Input / 1M",
            "Output / 1M",
            "Cache read / 1M",
            "Cache write / 1M",
        ]
        .into_iter()
        .zip(m.rates)
        {
            fields.push((label, price.to_string()));
        }
        if self.db.settings.source == Source::Manual {
            fields.push(("Input today", u.input.to_string()));
            fields.push(("Output today", u.output.to_string()));
            fields.push(("Extra spend today", u.cost.to_string()));
        }
        fields
    }
    pub fn apply(&mut self, index: Option<usize>, fields: &[String]) -> Result<(), String> {
        let mut it = fields.iter().map(|s| s.trim());
        let source = self.db.settings.source;
        let models = self.db.models_mut();
        let mut m = match index {
            Some(i) => models[i].clone(),
            None => {
                let name = it.next().unwrap_or("");
                valid_name(name)?;
                if models.iter().any(|m| m.name == name) {
                    return Err("That model already exists".into());
                }
                if models.len() >= 128 {
                    return Err("Remove a model first".into());
                }
                Model::new(name.into())
            }
        };
        let mut number = |integer: bool| -> Result<f64, String> {
            let v = it
                .next()
                .unwrap_or("")
                .replace(',', ".")
                .parse::<f64>()
                .map_err(|_| "Enter a number in each field")?;
            if !(0.0..=1e12).contains(&v) {
                return Err("Enter a nonnegative value up to 1 trillion".into());
            }
            if integer && v.fract() != 0. {
                return Err("Use whole numbers for tokens".into());
            }
            Ok(v)
        };
        if source != Source::Demo {
            m.daily = number(false)?;
            m.token_cap = number(true)? as u64;
            if m.daily == 0. && m.token_cap == 0 {
                return Err("Set a spend or token limit".into());
            }
        }
        for rate in &mut m.rates {
            *rate = number(false)?
        }
        if source == Source::Manual {
            m.days.retain(|d, _| *d > self.day - 30);
            m.days.insert(
                self.day,
                Usage {
                    input: number(true)? as u64,
                    output: number(true)? as u64,
                    cost: number(false)?,
                    ..Usage::default()
                },
            );
        }
        if let Some(i) = index {
            models[i] = m
        } else {
            self.removals.retain(|n| n != &m.name);
            self.page = models.len() / PER_PAGE;
            models.push(m)
        }
        if source == Source::Demo {
            self.db.demo_rates = Some(std::array::from_fn(|i| self.db.demo[i].rates));
        }
        Ok(())
    }
    // Merge preferences into the latest ledger under lock. A producer may have
    // submitted additional responses while the settings panel was open.
    pub fn save_into(&self, target: &mut Store) {
        target.settings = self.db.settings;
        target.manual.clone_from(&self.db.manual);
        target.demo_rates = self.db.demo_rates;
        target.live.retain(|m| !self.removals.contains(&m.name));
        for model in &self.db.live {
            if let Some(existing) = target.live.iter_mut().find(|m| m.name == model.name) {
                existing.daily = model.daily;
                existing.token_cap = model.token_cap;
                existing.rates = model.rates;
            } else {
                target.live.push(model.clone())
            }
        }
    }
}
