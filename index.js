const { Telegraf, Markup } = require('telegraf');
const bot = new Telegraf('8884618026:AAHvSWDWPD3I9YjX1vTRoQf8BuubYPfuDWU');

bot.start((e) => e.reply('مرحباً بك في بوت إيفا للأرقام! 🤖', Markup.inlineKeyboard([
    [Markup.button.callback('طلب رقم جديد 📱', 'get_number')],
    [Markup.button.callback('رصيدي 💰', 'balance')]
])));

bot.action('get_number', (e) => e.reply('جاري الاتصال بالسيرفر...'));
bot.action('balance', (e) => e.reply('رصيدك: 0 جنيه'));

bot.launch().then(() => console.log('Bot is running!'));
