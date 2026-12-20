#include <linux/acpi.h>
#include <linux/dmi.h>
#include <linux/init.h>
#include <linux/leds.h>
#include <linux/module.h>
#include <linux/platform_device.h>

/* KBBL in the ACPI EC region on the model matched below. */
#define HP_KBD_EC_OFFSET 0x28
#define HP_KBD_LEVEL_MASK 0x0f
#define HP_KBD_MAX_BRIGHTNESS 15
#define HP_KBD_LED_NAME "hp::kbd_backlight"

static struct platform_device *hp_kbd_pdev;
static struct led_classdev hp_kbd_led;

static enum led_brightness hp_kbd_get_brightness(struct led_classdev *led_cdev)
{
	u8 raw;
	int err;

	err = ec_read(HP_KBD_EC_OFFSET, &raw);
	if (err)
		return err;

	return raw & HP_KBD_LEVEL_MASK;
}

static int hp_kbd_set_brightness(struct led_classdev *led_cdev,
				 enum led_brightness brightness)
{
	if (brightness > HP_KBD_MAX_BRIGHTNESS)
		brightness = HP_KBD_MAX_BRIGHTNESS;

	return ec_write(HP_KBD_EC_OFFSET, brightness);
}

static const struct dmi_system_id hp_kbd_dmi[] = {
	{
		.matches = {
			DMI_EXACT_MATCH(DMI_SYS_VENDOR, "HP"),
			DMI_EXACT_MATCH(DMI_PRODUCT_NAME,
					"HP EliteBook 845 14 inch G9 Notebook PC"),
		},
	},
	{ }
};

static int __init hp_kbd_init(void)
{
	int brightness;
	int err;

	if (!dmi_check_system(hp_kbd_dmi))
		return -ENODEV;

	brightness = hp_kbd_get_brightness(&hp_kbd_led);
	if (brightness < 0)
		return brightness;

	hp_kbd_led.name = HP_KBD_LED_NAME;
	hp_kbd_led.max_brightness = HP_KBD_MAX_BRIGHTNESS;
	hp_kbd_led.brightness = brightness;
	hp_kbd_led.brightness_set_blocking = hp_kbd_set_brightness;
	hp_kbd_led.brightness_get = hp_kbd_get_brightness;

	hp_kbd_pdev = platform_device_register_simple(
		"hp-elitebook-kbd-backlight", PLATFORM_DEVID_NONE, NULL, 0);
	if (IS_ERR(hp_kbd_pdev))
		return PTR_ERR(hp_kbd_pdev);

	err = led_classdev_register(&hp_kbd_pdev->dev, &hp_kbd_led);
	if (err) {
		platform_device_unregister(hp_kbd_pdev);
		return err;
	}

	pr_info("registered %s with brightness %u/%u\n",
		hp_kbd_led.name, hp_kbd_led.brightness,
		hp_kbd_led.max_brightness);
	return 0;
}

static void __exit hp_kbd_exit(void)
{
	led_classdev_unregister(&hp_kbd_led);
	platform_device_unregister(hp_kbd_pdev);
}

module_init(hp_kbd_init);
module_exit(hp_kbd_exit);

MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("HP EliteBook 845 G9 keyboard backlight LED driver");
