use objc2::AnyThread;
mod draw;
use crate::{
    model::*,
    state::*,
    storage::{self, directory, today},
};
use objc2::{
    DefinedClass, MainThreadOnly, define_class, msg_send,
    rc::{Retained, autoreleasepool},
    sel,
};
use objc2_app_kit::*;
use objc2_foundation::*;
use std::cell::RefCell;

fn rect(x: f64, y: f64, w: f64, h: f64) -> NSRect {
    NSRect::new(NSPoint::new(x, y), NSSize::new(w, h))
}
fn channel() -> &'static NSString {
    ns_string!("org.curie.TokenRail.usageDidChange")
}
pub fn notify() {
    autoreleasepool(|_| unsafe {
        NSDistributedNotificationCenter::defaultCenter()
            .postNotificationName_object_userInfo_deliverImmediately(channel(), None, None, true)
    });
}

#[derive(Clone, Copy)]
enum Action {
    Pin(usize),
    Page(isize),
    Sidebar,
    Costs,
    Edit(Option<usize>),
    Cancel,
    Save,
    Currency,
    Detail,
    Select(usize, usize),
    Quit,
    Remove,
}
#[derive(Default)]
struct Data {
    state: RefCell<State>,
    fields: RefCell<Vec<Retained<NSTextField>>>,
    icons: RefCell<draw::Icons>,
    hits: RefCell<Vec<(NSRect, Action)>>,
}

// Borderless panels normally refuse keyboard focus. Only request it for the editor.
define_class!(
    #[unsafe(super = NSPanel)]
    #[thread_kind = MainThreadOnly]
    struct Panel;
    impl Panel {
        #[unsafe(method(canBecomeKeyWindow))]
        fn key(&self)->bool{true}
    }
);

define_class!(
    #[unsafe(super = NSView)]
    #[thread_kind = MainThreadOnly]
    #[ivars = Data]
    struct Rail;
    impl Rail {
        #[unsafe(method(isFlipped))]
        fn flipped(&self)->bool{true}
        #[unsafe(method(acceptsFirstMouse:))]
        fn first(&self,_event:Option<&NSEvent>)->bool{true}
        #[unsafe(method(drawRect:))]
        fn draw(&self,dirty:NSRect){
            NSColor::clearColor().setFill();
            NSRectFillUsingOperation(dirty, NSCompositingOperation::Copy);
            let data=self.ivars();
            draw::Canvas{icons:&mut data.icons.borrow_mut(),hits:&mut data.hits.borrow_mut()}.paint(&data.state.borrow());
        }
        #[unsafe(method(mouseEntered:))]
        fn enter(&self,event:&NSEvent){
            self.cancel_hide();
            self.pointer(event);
        }
        #[unsafe(method(mouseMoved:))]
        fn moved(&self,event:&NSEvent){
            self.pointer(event);
        }
        #[unsafe(method(mouseExited:))]
        fn exit(&self,_event:&NSEvent){
            self.delay_hide(0.52)
        }
        #[unsafe(method(hideRail:))]
        fn hide(&self,_obj:Option<&NSObject>){
            let Some(win)=self.window() else{return};
            let p=win.mouseLocationOutsideOfEventStream();
            let mut s=self.ivars().state.borrow_mut();
            if s.screen!=Screen::Rail {return}
            let (w,h)=draw::size(&s);
            if p.x>=0. && p.x<=w && p.y>=0. && p.y<=h {return}
            s.hide();
            drop(s);
            self.layout();
        }
        #[unsafe(method(mouseDown:))]
        fn down(&self,event:&NSEvent){
            let p=self.convertPoint_fromView(event.locationInWindow(),None);
            let hit=self.ivars().hits.borrow().iter().find(|(r,_)|{
                p.x>=r.origin.x && p.x<r.origin.x+r.size.width &&
                p.y>=r.origin.y && p.y<r.origin.y+r.size.height
            }).map(|(_,a)|*a);
            if let Some(action)=hit { self.action(action) }
        }
        #[unsafe(method(rightMouseDown:))]
        fn menu(&self,_event:&NSEvent){
            if matches!(self.ivars().state.borrow().screen,Screen::Dot|Screen::Rail) {self.action(Action::Sidebar)}
        }
        #[unsafe(method(refreshRail:))]
        fn refresh(&self,_notification:&NSNotification){
            if matches!(self.ivars().state.borrow().screen,Screen::Dot|Screen::Rail) {
                self.reload(false)
            }
            self.layout();
        }
    }
);

impl Rail {
    fn pointer(&self, event: &NSEvent) {
        let p = self.convertPoint_fromView(event.locationInWindow(), None);
        let mut s = self.ivars().state.borrow_mut();
        match s.screen {
            Screen::Dot => {
                s.screen = Screen::Rail;
            }
            Screen::Rail => {
                let (w, h) = draw::size(&s);
                let hover =
                    if p.x >= w - 68. && p.y >= 24. && p.y < 24. + s.visible().len() as f64 * 88. {
                        Some(s.page * PER_PAGE + ((p.y - 24.) / 88.) as usize)
                    } else if p.x < w - 68. && p.y < h - 80. {
                        s.hover
                    } else {
                        None
                    };
                if hover == s.hover {
                    return;
                }
                s.hover = hover;
            }
            _ => return,
        }
        drop(s);
        self.layout();
    }
    fn cancel_hide(&self) {
        unsafe {
            NSObject::cancelPreviousPerformRequestsWithTarget_selector_object(
                self,
                sel!(hideRail:),
                None,
            )
        }
    }
    fn delay_hide(&self, seconds: f64) {
        self.cancel_hide();
        let obj: &NSObject = self;
        unsafe { obj.performSelector_withObject_afterDelay(sel!(hideRail:), None, seconds) }
    }
    fn layout(&self) {
        let Some(window) = self.window() else { return };
        let Some(screen) = NSScreen::screens(self.mtm()).firstObject() else {
            return;
        };
        let frame = screen.visibleFrame();
        let (w, h) = draw::size(&self.ivars().state.borrow());
        let bounds = rect(
            frame.origin.x + frame.size.width - w,
            (frame.origin.y + (frame.size.height - h) * 0.5).round(),
            w,
            h,
        );
        if window.frame() != bounds {
            window.setFrame_display(bounds, false)
        }
        self.setNeedsDisplay(true);
    }
    fn reload(&self, close: bool) {
        let mut s = self.ivars().state.borrow_mut();
        match storage::read(&directory()) {
            Ok(db) => {
                let mut fresh = State::load(db, today());
                if !close {
                    fresh.screen = s.screen;
                    fresh.page = s.page.min(fresh.pages() - 1);
                    fresh.hover = s.hover;
                    fresh.pin = s.pin;
                } else {
                    fresh.page = s.page.min(fresh.pages() - 1)
                }
                *s = fresh;
            }
            Err(e) => {
                s.screen = Screen::Sidebar;
                s.error = e
            }
        }
    }
    fn fields(&self) {
        let data = self.ivars();
        let Some(win) = self.window() else { return };
        let mut fields = data.fields.borrow_mut();
        win.makeFirstResponder(None);
        for field in fields.drain(..) {
            field.removeFromSuperview()
        }
        let values = {
            let s = data.state.borrow();
            if let Screen::Edit(i) = s.screen {
                s.editor(i)
            } else {
                if win.isKeyWindow() {
                    win.orderOut(None);
                    win.orderFrontRegardless();
                }
                return;
            }
        };
        for (i, (_, value)) in values.iter().enumerate() {
            let f = NSTextField::initWithFrame(
                NSTextField::alloc(self.mtm()),
                rect(169., 76. + 30. * i as f64, 164., 21.),
            );
            f.setEditable(true);
            f.setSelectable(true);
            f.setBezeled(false);
            f.setBordered(false);
            f.setDrawsBackground(false);
            f.setFont(Some(&NSFont::systemFontOfSize(13.)));
            f.setTextColor(Some(&NSColor::whiteColor()));
            f.setUsesSingleLineMode(true);
            f.setStringValue(&NSString::from_str(value));
            self.addSubview(&f);
            fields.push(f)
        }
        for i in 0..fields.len() {
            unsafe { fields[i].setNextKeyView(Some(&fields[(i + 1) % fields.len()])) }
        }
        win.makeKeyAndOrderFront(None);
        win.makeFirstResponder(Some(&fields[0]));
    }
    fn action(&self, a: Action) {
        let data = self.ivars();
        if matches!(a, Action::Quit) {
            NSApplication::sharedApplication(self.mtm()).terminate(None);
            return;
        }
        self.cancel_hide();
        let mut s = data.state.borrow_mut();
        let before = s.screen;
        let mut close = false;
        s.error.clear();
        if !matches!(a, Action::Remove) {
            s.confirm = false
        }
        match a {
            Action::Pin(i) => s.pin = if s.pin == Some(i) { None } else { Some(i) },
            Action::Page(dir) => s.change_page(dir),
            Action::Sidebar => s.screen = Screen::Sidebar,
            Action::Costs => s.screen = Screen::Costs,
            Action::Detail => s.detail = !s.detail,
            Action::Edit(i) => s.screen = Screen::Edit(i),
            Action::Currency => s.db.settings.usd = !s.db.settings.usd,
            Action::Select(row, index) => {
                let prefs = &mut s.db.settings;
                match row {
                    0 => prefs.display = [Display::Percent, Display::Money, Display::Tokens][index],
                    1 => {
                        prefs.source = [Source::Demo, Source::Manual, Source::Live][index];
                        s.page = 0
                    }
                    _ => prefs.period = [Period::Today, Period::Week, Period::Month][index],
                }
            }
            Action::Remove => {
                if let Screen::Edit(Some(i)) = before {
                    if s.confirm {
                        let model = s.db.models_mut().remove(i);
                        if s.db.settings.source == Source::Live {
                            s.removals.push(model.name)
                        }
                        s.page = s.page.min(s.pages() - 1);
                        s.confirm = false;
                        s.screen = Screen::Costs;
                    } else {
                        s.confirm = true
                    }
                }
            }
            Action::Save => {
                if let Screen::Edit(i) = before {
                    let values: Vec<_> = data
                        .fields
                        .borrow()
                        .iter()
                        .map(|f| f.stringValue().to_string())
                        .collect();
                    match s.apply(i, &values) {
                        Ok(()) => s.screen = Screen::Costs,
                        Err(e) => s.error = e,
                    }
                } else {
                    match storage::update(&directory(), |db| {
                        s.save_into(db);
                        Ok(())
                    }) {
                        Ok(_) => close = true,
                        Err(e) => s.error = e,
                    }
                }
            }
            Action::Cancel => {
                if matches!(before, Screen::Edit(_)) {
                    s.screen = Screen::Costs
                } else {
                    close = true
                }
            }
            Action::Quit => unreachable!(),
        }
        let rebuild = before != s.screen
            && (matches!(before, Screen::Edit(_)) || matches!(s.screen, Screen::Edit(_)));
        drop(s);
        if close {
            self.reload(true);
            self.delay_hide(0.52)
        }
        self.layout();
        if rebuild {
            self.fields()
        }
    }
}

fn edit_menu(app: &NSApplication, mtm: MainThreadMarker) {
    let menu = NSMenu::new(mtm);
    let edit = NSMenu::new(mtm);
    let item = NSMenuItem::new(mtm);
    item.setSubmenu(Some(&edit));
    menu.addItem(&item);
    for (title, key, action) in [
        ("Cut", "x", sel!(cut:)),
        ("Copy", "c", sel!(copy:)),
        ("Paste", "v", sel!(paste:)),
        ("Select All", "a", sel!(selectAll:)),
    ] {
        unsafe {
            edit.addItemWithTitle_action_keyEquivalent(
                &NSString::from_str(title),
                Some(action),
                &NSString::from_str(key),
            );
        }
    }
    app.setMainMenu(Some(&menu));
}

pub fn launch() {
    let mtm = MainThreadMarker::new().unwrap();
    let (app, _window) = autoreleasepool(|_| {
        let app = NSApplication::sharedApplication(mtm);
        app.setActivationPolicy(NSApplicationActivationPolicy::Accessory);
        edit_menu(&app, mtm);
        let window: Retained<Panel> = unsafe {
            msg_send![Panel::alloc(mtm),
            initWithContentRect:rect(0.,0.,68.,374.),
            styleMask:NSWindowStyleMask::NonactivatingPanel,
            backing:NSBackingStoreType::Buffered,
            defer:false]
        };
        unsafe { window.setReleasedWhenClosed(false) }
        window.setHidesOnDeactivate(false);
        window.setBecomesKeyOnlyIfNeeded(true);
        window.setLevel(NSStatusWindowLevel);
        window.setOpaque(false);
        window.setHasShadow(false);
        window.setBackgroundColor(Some(&NSColor::clearColor()));
        window.setCollectionBehavior(
            NSWindowCollectionBehavior::CanJoinAllSpaces
                | NSWindowCollectionBehavior::FullScreenAuxiliary
                | NSWindowCollectionBehavior::Stationary
                | NSWindowCollectionBehavior::IgnoresCycle,
        );
        window.setAcceptsMouseMovedEvents(true);
        let rail = Rail::alloc(mtm).set_ivars(Data::default());
        let rail: Retained<Rail> =
            unsafe { msg_send![super(rail),initWithFrame:rect(0.,0.,68.,374.)] };
        window.setContentView(Some(&rail));
        let opts = NSTrackingAreaOptions::ActiveAlways
            | NSTrackingAreaOptions::InVisibleRect
            | NSTrackingAreaOptions::MouseEnteredAndExited
            | NSTrackingAreaOptions::MouseMoved;
        // Window retains the rail, which owns its tracking area for the app's lifetime.
        unsafe {
            let area = NSTrackingArea::initWithRect_options_owner_userInfo(
                NSTrackingArea::alloc(),
                NSRect::ZERO,
                opts,
                Some(&rail),
                None,
            );
            rail.addTrackingArea(&area);
            NSDistributedNotificationCenter::defaultCenter().addObserver_selector_name_object(
                &rail,
                sel!(refreshRail:),
                Some(channel()),
                None,
            );
            for event in [
                NSCalendarDayChangedNotification,
                NSApplicationDidChangeScreenParametersNotification,
            ] {
                NSNotificationCenter::defaultCenter().addObserver_selector_name_object(
                    &rail,
                    sel!(refreshRail:),
                    Some(event),
                    None,
                );
            }
            NSWorkspace::sharedWorkspace()
                .notificationCenter()
                .addObserver_selector_name_object(
                    &rail,
                    sel!(refreshRail:),
                    Some(NSWorkspaceDidWakeNotification),
                    None,
                );
        }
        rail.reload(true);
        rail.layout();
        window.orderFrontRegardless();
        rail.delay_hide(3.0);
        (app, window)
    });
    app.run();
}
