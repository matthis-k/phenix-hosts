#include <linux/acpi.h>
#include <linux/dmi.h>
#include <linux/init.h>
#include <linux/kconfig.h>
#include <linux/leds.h>
#include <linux/module.h>
#include <linux/mutex.h>
#include <linux/platform_device.h>
#include <linux/sysfs.h>
#include <linux/workqueue.h>
#include <linux/wmi.h>

#define HP_KBD_EC_OFFSET 0x28
#define HP_KBD_LEVEL_MASK 0x0f
#define HP_KBD_MAX_BRIGHTNESS 15
#define HP_KBD_LED_NAME "hp::kbd_backlight"
#define HP_WMI_EVENT_GUID "95F24279-4D7B-4334-9387-ACCDC67EF61C"

static unsigned int poll_ms = 1000;
module_param(poll_ms, uint, 0444);
MODULE_PARM_DESC(poll_ms, "Keyboard backlight poll interval in ms (0 disables polling)");

static DEFINE_MUTEX(hp_kbd_lock);
static struct platform_device *hp_kbd_pdev;
static struct led_classdev hp_kbd_led;
static struct work_struct hp_kbd_event_work;
static struct delayed_work hp_kbd_poll_work;
static enum led_brightness hp_kbd_last_brightness;
static bool hp_kbd_registered;
static bool hp_kbd_wmi_registered;

#if !IS_ENABLED(CONFIG_LEDS_BRIGHTNESS_HW_CHANGED)
static int hp_kbd_hw_changed = -1;

static ssize_t brightness_hw_changed_show(struct device *dev,
					   struct device_attribute *attr,
					   char *buf)
{
	if (hp_kbd_hw_changed < 0)
		return -ENODATA;
	return sysfs_emit(buf, "%d\n", hp_kbd_hw_changed);
}
static DEVICE_ATTR_RO(brightness_hw_changed);

static struct attribute *hp_kbd_led_attrs[] = {
	&dev_attr_brightness_hw_changed.attr,
	NULL,
};

static const struct attribute_group hp_kbd_led_group = {
	.attrs = hp_kbd_led_attrs,
};

static const struct attribute_group *hp_kbd_led_groups[] = {
	&hp_kbd_led_group,
	NULL,
};
#endif

static int hp_kbd_read_level(enum led_brightness *brightness)
{
	u8 raw;
	int err;

	err = ec_read(HP_KBD_EC_OFFSET, &raw);
	if (err)
		return err;

	*brightness = raw & HP_KBD_LEVEL_MASK;
	return 0;
}

static enum led_brightness hp_kbd_get_brightness(struct led_classdev *led_cdev)
{
	enum led_brightness brightness = hp_kbd_last_brightness;

	mutex_lock(&hp_kbd_lock);
	if (hp_kbd_read_level(&brightness))
		brightness = hp_kbd_last_brightness;
	mutex_unlock(&hp_kbd_lock);

	return brightness;
}

static int hp_kbd_set_brightness(struct led_classdev *led_cdev,
				 enum led_brightness brightness)
{
	int err;

	if (brightness > HP_KBD_MAX_BRIGHTNESS)
		brightness = HP_KBD_MAX_BRIGHTNESS;

	mutex_lock(&hp_kbd_lock);
	err = ec_write(HP_KBD_EC_OFFSET, brightness);
	if (!err)
		hp_kbd_last_brightness = brightness;
	mutex_unlock(&hp_kbd_lock);

	return err;
}

static void hp_kbd_notify_hw_changed(enum led_brightness brightness)
{
#if IS_ENABLED(CONFIG_LEDS_BRIGHTNESS_HW_CHANGED)
	led_classdev_notify_brightness_hw_changed(&hp_kbd_led, brightness);
#else
	hp_kbd_hw_changed = brightness;
	if (hp_kbd_led.dev)
		sysfs_notify(&hp_kbd_led.dev->kobj, NULL,
			     "brightness_hw_changed");
#endif
}

static void hp_kbd_sync_hw_changed(void)
{
	enum led_brightness brightness;
	bool changed = false;

	if (!hp_kbd_registered)
		return;

	mutex_lock(&hp_kbd_lock);
	if (!hp_kbd_read_level(&brightness)
	    && brightness != hp_kbd_last_brightness) {
		hp_kbd_last_brightness = brightness;
		changed = true;
	}
	mutex_unlock(&hp_kbd_lock);

	if (!changed)
		return;

	led_update_brightness(&hp_kbd_led);
	hp_kbd_notify_hw_changed(hp_kbd_led.brightness);
}

static void hp_kbd_event_work_fn(struct work_struct *work)
{
	hp_kbd_sync_hw_changed();
}

static void hp_kbd_poll_work_fn(struct work_struct *work)
{
	if (!hp_kbd_registered)
		return;

	hp_kbd_sync_hw_changed();
	if (hp_kbd_registered && poll_ms)
		schedule_delayed_work(&hp_kbd_poll_work,
				      msecs_to_jiffies(poll_ms));
}

static void hp_kbd_wmi_notify(struct wmi_device *wdev,
			      union acpi_object *data)
{
	if (hp_kbd_registered)
		schedule_work(&hp_kbd_event_work);
}

static int hp_kbd_wmi_probe(struct wmi_device *wdev, const void *context)
{
	return 0;
}

static const struct wmi_device_id hp_kbd_wmi_ids[] = {
	{ .guid_string = HP_WMI_EVENT_GUID },
	{ }
};
MODULE_DEVICE_TABLE(wmi, hp_kbd_wmi_ids);

static struct wmi_driver hp_kbd_wmi_driver = {
	.driver = {
		.name = "hp-elitebook-kbd-backlight-wmi",
	},
	.id_table = hp_kbd_wmi_ids,
	.probe = hp_kbd_wmi_probe,
	.notify = hp_kbd_wmi_notify,
};

static const struct dmi_system_id hp_kbd_dmi[] = {
	{
		.matches = {
			DMI_MATCH(DMI_SYS_VENDOR, "HP"),
			DMI_MATCH(DMI_PRODUCT_NAME,
				  "HP EliteBook 845 14 inch G9 Notebook PC"),
		},
	},
	{ }
};
MODULE_DEVICE_TABLE(dmi, hp_kbd_dmi);

static int __init hp_kbd_init(void)
{
	enum led_brightness brightness;
	int err;

	if (!dmi_check_system(hp_kbd_dmi))
		return -ENODEV;

	err = hp_kbd_read_level(&brightness);
	if (err) {
		pr_err("failed to read EC keyboard backlight level: %d\n", err);
		return err;
	}

	hp_kbd_last_brightness = brightness;
	hp_kbd_led.name = HP_KBD_LED_NAME;
	hp_kbd_led.max_brightness = HP_KBD_MAX_BRIGHTNESS;
	hp_kbd_led.brightness = brightness;
	hp_kbd_led.brightness_set_blocking = hp_kbd_set_brightness;
	hp_kbd_led.brightness_get = hp_kbd_get_brightness;
	hp_kbd_led.flags = LED_CORE_SUSPENDRESUME;

	INIT_WORK(&hp_kbd_event_work, hp_kbd_event_work_fn);
	INIT_DELAYED_WORK(&hp_kbd_poll_work, hp_kbd_poll_work_fn);

#if IS_ENABLED(CONFIG_LEDS_BRIGHTNESS_HW_CHANGED)
	hp_kbd_led.flags |= LED_BRIGHT_HW_CHANGED;
#else
	hp_kbd_led.groups = hp_kbd_led_groups;
#endif

	hp_kbd_pdev = platform_device_register_simple(
		"hp-elitebook-kbd-backlight", PLATFORM_DEVID_NONE, NULL, 0);
	if (IS_ERR(hp_kbd_pdev))
		return PTR_ERR(hp_kbd_pdev);

	err = led_classdev_register(&hp_kbd_pdev->dev, &hp_kbd_led);
	if (err) {
		platform_device_unregister(hp_kbd_pdev);
		return err;
	}

	hp_kbd_registered = true;

	err = wmi_driver_register(&hp_kbd_wmi_driver);
	if (err)
		pr_warn("failed to register WMI event driver: %d\n", err);
	else
		hp_kbd_wmi_registered = true;

	if (poll_ms)
		schedule_delayed_work(&hp_kbd_poll_work,
				      msecs_to_jiffies(poll_ms));

	pr_info("registered %s with brightness %u/%u\n",
		hp_kbd_led.name, hp_kbd_led.brightness,
		hp_kbd_led.max_brightness);
	return 0;
}

static void __exit hp_kbd_exit(void)
{
	hp_kbd_registered = false;
	if (hp_kbd_wmi_registered)
		wmi_driver_unregister(&hp_kbd_wmi_driver);
	cancel_work_sync(&hp_kbd_event_work);
	cancel_delayed_work_sync(&hp_kbd_poll_work);
	led_classdev_unregister(&hp_kbd_led);
	platform_device_unregister(hp_kbd_pdev);
}

module_init(hp_kbd_init);
module_exit(hp_kbd_exit);

MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("HP EliteBook 845 G9 keyboard backlight LED driver");
