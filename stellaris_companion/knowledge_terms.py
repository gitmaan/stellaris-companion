"""English game terms for questions asked in the app's other languages.

The mechanics packs are written in English, so a question in another language is
turned into the English terms it mentions before it is matched against them.

Each row maps one English term to its wording in the other languages, separated by
"|". Case and accents are ignored. A word matches whole unless "*" marks where it
may continue: "flotte*" also matches "Flottenstärke", and "*wachstum" also matches
"Bevölkerungswachstum". The longest wording at a position wins. Japanese and
Chinese have no word breaks, so their wording matches anywhere.
"""

from __future__ import annotations

import re
import unicodedata

LANGUAGES = ("de", "fr", "es", "pt-BR", "ja", "zh-Hans")

# English term: (German, French, Spanish, Brazilian Portuguese, Japanese, Chinese)
GAME_TERMS: dict[str, tuple[str, str, str, str, str, str]] = {
    # Fleets and war
    "naval capacity": (
        "flottenkapazitat*|flottenlimit*|marinekapazitat*|flottenobergrenze*",
        "capacite* naval*|capacite* de flotte*|capacite* de la flotte|limite* naval*|limite* de flotte*",
        "capacidad* naval*|capacidad* de flota*|capacidad* de la flota|limite* naval*|limite* de flota*",
        "capacidade* nava*|capacidade* de frota*|capacidade* da frota|limite* nava*|limite* de frota*|limite da marinha",
        "海軍許容量|艦隊許容量|海軍容量|艦隊容量|海軍上限|艦隊上限|海軍キャパシティ|海軍キャパ|艦隊キャパ",
        "舰队容量|海军容量|舰队上限|海军上限|舰容",
    ),
    "capacity": (
        "*kapazitat*",
        "capacite*",
        "capacidad|capacidades",
        "capacidade*",
        "許容量|容量",
        "容量|上限",
    ),
    "fleet": (
        "*flotte*",
        "flotte*|armada*",
        "flota|flotas|armada*",
        "frota*|armada*",
        "艦隊",
        "舰队",
    ),
    "naval": (
        "marine",
        "naval|navale|navales|navals|navaux",
        "naval|navales",
        "naval|navais",
        "海軍",
        "海军",
    ),
    "ship": (
        "*schiff*",
        "vaisseau*|navire*",
        "nave|naves|buque*|barco*",
        "nave|naves|navio*",
        "艦船|宇宙船|船",
        "舰船|飞船|船只|战舰",
    ),
    "science ship": (
        "forschungsschiff*|wissenschaftsschiff*",
        "vaisseau* scientifique*|navire* scientifique*|vaisseau* de recherche",
        "nave* cientific*|nave* de investigacion|nave* de ciencia",
        "nave* cientific*|nave* de pesquisa|nave* de ciencia",
        "科学船|調査船|探査船",
        "科研船|科考船|科学船",
    ),
    "colony ship": (
        "kolonieschiff*|kolonisierungsschiff*",
        "vaisseau* colonia*|vaisseau* de colonisation",
        "nave* colonia*|nave* de colonizacion",
        "nave* colonia*|nave* de colonizacao",
        "コロニー船|植民船|入植船",
        "殖民船",
    ),
    "starbase": (
        "sternenbasis|sternenbasen|sternbasis|sternbasen|raumbasis|raumbasen|raumstation*|sternenfestung*",
        "base* stellaire*|base* spatiale*|station* spatiale*|starbase*",
        "base* estelar*|base* espacial*|estacion* espacial*",
        "base* estelar*|base* espacia*|base* estelares|estac* espacia*",
        "星系基地|宇宙基地|スターベース|恒星基地",
        "恒星基地|星基|太空基地|空间站|星际基地|星港",
    ),
    "station": (
        "station|stationen",
        "station|stations",
        "estacion|estaciones",
        "estacao|estacoes",
        "ステーション",
        "站点",
    ),
    "anchorage": (
        "ankerplatz*|ankerplatze*",
        "mouillage*|ancrage*",
        "fondeadero*|anclaje*",
        "ancoradouro*|ancorage*",
        "停泊地|係留所|泊地",
        "锚地|停泊处|锚泊",
    ),
    "shipyard": (
        "*werft*",
        "chantier* nava*|chantier* spatia*",
        "astillero*",
        "estaleiro*",
        "造船所|シップヤード",
        "船坞|造船厂",
    ),
    "dock": (
        "angedockt*|dock*|andock*",
        "amarre*",
        "atracad*|amarrad*",
        "atracad*|docad*",
        "ドック|停泊中",
        "停靠|入坞",
    ),
    "platform": (
        "verteidigungsplattform*|plattform*",
        "plateforme*",
        "plataforma*",
        "plataforma*",
        "プラットフォーム",
        "平台",
    ),
    "upkeep": (
        "*unterhalt|*unterhalts*",
        "entretien*|maintenance",
        "mantenimiento*",
        "manutencao",
        "維持費",
        "维护费|维持费",
    ),
    "doctrine": (
        "*doktrin*",
        "doctrine*",
        "doctrina*",
        "doutrina*",
        "ドクトリン|教義",
        "学说|作战理论|条令",
    ),
    "soldier": ("soldat*", "soldat*", "soldado*", "soldado*", "兵士|軍人", "士兵|军人"),
    "army": (
        "armee*|bodentruppe*|landungstruppe*",
        "armee*|troupe*",
        "ejercito*|tropa*",
        "exercito*|tropa*",
        "地上軍|陸軍|軍隊|陸上部隊|地上部隊",
        "陆军|军队|地面部队|登陆部队",
    ),
    "invade": (
        "invasion*|einmarsch*|invadier*|einfall*|einnehm*|einzunehm*",
        "envahi*|invasion*|invad*|prendre d'assaut",
        "invad*|invasion*",
        "invad*|invasao|invaso*",
        "侵攻|侵略|攻め込|占領するのに|攻略する",
        "入侵|登陆|攻占|打下|占领一",
    ),
    "combat": ("*kampf*|gefecht*", "combat*", "combate*", "combate*", "戦闘|交戦", "战斗|交战"),
    "battle": ("schlacht*", "bataille*", "batalla*", "batalha*", "会戦|バトル", "会战|战役"),
    "war": (
        "krieg|kriege|kriegs*|*krieg",
        "guerre*|entrer en guerre",
        "guerra*|entrar en guerra",
        "guerra*|entrar em guerra|guerrear",
        "戦争|開戦",
        "战争|开战|打仗|战事|宣战",
    ),
    "disengage": (
        "ruckzug*|zieh* sich zuruck|abkoppel*|loslos*|sich zuruckzieh*|losen sich|sich losen|entkomm*|absetz*|disengag*|ziehen sich|zieht sich|zuruckzieh*|flieh*|flucht|fluchten",
        "desengag*|desengager|se retir*|retraite*|decroch*|se replie*|fuient|fuir|fuite",
        "desenganch*|retira|retiran|retiram|retirar|retirarse|retirad*|se desacopl*|desvincul*|se separan|huyen|huir|huye",
        "desengaj*|retira|retiran|retiram|retirar|retirarse|retirad*|recuam|recuar|recuo|se desvincul*|fogem|fugir|foge",
        "離脱|撤退|戦線離脱|逃げ",
        "脱离|撤退|脱战|撤离|逃跑|逃离",
    ),
    "disappear": (
        "verschwind*|verschwund*",
        "disparai*|disparu*",
        "desaparec*",
        "desaparec*|somem|sumir*",
        "消える|消えた|消滅|消えて",
        "消失|不见",
    ),
    "armor": (
        "*panzer*|rustung*",
        "blindage*|armure*",
        "blindaje*|armadura*",
        "blindage*|armadura*",
        "装甲|アーマー",
        "护甲|装甲",
    ),
    "shield": (
        "schild|schilde|schilden|schutzschild*",
        "bouclier*",
        "escudo*",
        "escudo*",
        "シールド|防盾",
        "护盾",
    ),
    "hull": ("hulle|rumpf*|hullen*", "coque*", "casco*", "casco*", "船体", "船体"),
    "repair": (
        "reparier*|reparatur*",
        "repar*",
        "repar*",
        "repar*|conserto*|consert*",
        "修理|修復",
        "维修|修理|修复",
    ),
    "regen": (
        "*regeneration*|regenerier*",
        "regener*",
        "regener*",
        "regener*",
        "再生|回復",
        "再生|回复",
    ),
    "weapon": ("*waffe*", "arme|armes", "arma|armas", "arma|armas", "武器|兵器", "武器"),
    "defense": ("verteidigung*", "defens*", "defens*", "defes*", "防衛|防御", "防御"),
    "military": ("militar*", "militair*", "militar*", "militar*", "軍事", "军事"),
    "military power": (
        "flottenstarke*|militarstarke*",
        "puissance militaire|puissance de flotte",
        "poder militar|poder de flota",
        "poder militar|poder da frota|poder de frota",
        "軍事力|艦隊戦力",
        "军力|舰队战力|军事实力",
    ),
    "threat": ("bedrohung*", "menace*", "amenaza*", "ameaca*", "脅威", "威胁"),
    "crisis": ("*krise*", "crise*", "crisis", "crise*", "危機|クライシス", "危机|天灾"),
    "endgame": (
        "endgame*|endspiel*|spatspiel*",
        "fin de partie|endgame",
        "final de la partida|final del juego|endgame|fase final|juego tardio",
        "fim de jogo|final do jogo|endgame|fim do jogo|fase final",
        "終盤|エンドゲーム|終局",
        "终局|后期|末期|游戏后期",
    ),
    "fallen empire": (
        "gefallen* reich*|gefallen* imperi*",
        "empire* dechu*|empire* decadent*",
        "imperio* caido*|imperio* decadente*",
        "imperio* decaido*|imperio* caido*|imperio* decadente*",
        "没落帝国|没落した帝国",
        "堕落帝国|失落帝国",
    ),
    "fallen": ("gefallen*", "dechu*", "caido*", "decaido*|caido*", "没落", "堕落"),
    "awakened": ("erwacht*", "eveille*|reveille*", "despert*", "despert*", "覚醒", "觉醒"),
    "bombardment": (
        "*bombard*|bombenangriff*",
        "bombard*",
        "bombarde*",
        "bombarde*",
        "爆撃",
        "轰炸",
    ),
    "orbital": ("*orbital*", "orbital*|orbitaux|en orbite", "orbital*", "orbita*", "軌道", "轨道"),
    "surrender": (
        "kapitul*|aufgeb*|aufgibt|sich ergeb*|ergibt sich|ergeben sich",
        "capitul*|se rend*|rendre les armes|reddition*",
        "rendir*|rinde*|rendicion*|capitul*",
        "render*|rendem|rendicao|capitul*",
        "降伏",
        "投降",
    ),
    "occupation": ("besetz*|besatzung*", "occup*", "ocupa*", "ocupa*", "占領", "占领"),
    "join": (
        "beitret*|beitritt*|anschliesse|anschliessen|anschliesst|anschluss*|einzutret*",
        "rejoindre|rejoign*|adher*|integrer|entrer dans|rejoins",
        "unir*|entrar en una|entrar en la|unirme*|ingres*|unirse",
        "entrar em uma|entrar numa|entrar na|juntar*|ingress*|aderir|entro em|entro numa|entro na",
        "参加|加盟|加入|入る",
        "加入|参加",
    ),
    "hopeless": (
        "aussichtslos*|hoffnungslos*",
        "desespere*|sans espoir",
        "desesperad*|sin esperanza",
        "desesperad*|sem esperanca",
        "絶望",
        "无望|绝望",
    ),
    "casus belli": (
        "kriegsgrund*",
        "casus belli",
        "casus belli",
        "casus belli",
        "開戦事由",
        "宣战理由",
    ),
    "command limit": (
        "kommandolimit*|befehlslimit*|kommandogrenze*|kommandokapazitat*|flottengrossenlimit*",
        "limite* de commandement|capacite* de commandement",
        "limite* de mando|limite* de comando|capacidad* de mando",
        "limite* de comando|capacidade* de comando",
        "指揮上限|指揮限界|コマンド上限|コマンドリミット",
        "指挥上限|指挥限制|统率上限",
    ),
    "civilian": (
        "zivilist*|zivilbevolkerung*",
        "civil|civils",
        "civil|civiles",
        "civil|civis",
        "民間人|市民",
        "平民",
    ),
    "revolt": (
        "revolt*|aufstand*|rebell*",
        "revolte*|rebellion*|souleve*",
        "revuelta*|rebelion*|sublevacion*",
        "revolta*|rebeliao|rebelioes",
        "反乱|暴動",
        "叛乱|起义|暴动|叛变",
    ),
    "corvette": ("korvette*", "corvette*", "corbeta*", "corveta*", "コルベット", "护卫舰"),
    "destroyer": (
        "zerstorer*",
        "destroyer*",
        "destructor*",
        "destroier*|contratorpedeiro*",
        "駆逐艦",
        "驱逐舰",
    ),
    "cruiser": ("kreuzer*", "croiseur*", "crucero*", "cruzador*", "巡洋艦", "巡洋舰"),
    "battleship": ("schlachtschiff*", "cuirasse*", "acorazado*", "encouracado*", "戦艦", "战列舰"),
    "module": (
        "modul|module|modulen",
        "module|modules",
        "modulo|modulos",
        "modulo|modulos",
        "モジュール",
        "模块",
    ),
    "fortress": ("festung*", "forteresse*", "fortaleza*", "fortaleza*", "要塞", "要塞"),
    "status quo": (
        "status quo",
        "status quo",
        "status quo",
        "status quo",
        "現状維持",
        "维持现状|现状和平",
    ),
    "claim": (
        "anspruch*|anspruche*",
        "revendi*",
        "reclamacion*|reclamo*|reivindic*",
        "reivindic*",
        "請求権|領有権",
        "宣称",
    ),
    "enemy": ("feind*|gegner*", "ennemi*", "enemig*", "inimig*", "敵", "敌人|敌方|敌国"),
    "total war": (
        "totaler krieg|totale* krieg*",
        "guerre* totale*",
        "guerra* total*",
        "guerra* tota*",
        "総力戦|全面戦争",
        "全面战争",
    ),
    # Economy
    "trade": (
        "*handel*|handelswert*",
        "commerc*|echange* commercia*",
        "comerci*",
        "comerci*",
        "交易|貿易",
        "贸易",
    ),
    "market": (
        "markt*|*markt",
        "marche|marches",
        "mercado*",
        "mercado*",
        "市場|マーケット",
        "市场",
    ),
    "market currency": (
        "marktwahrung*",
        "monnaie* du marche|monnaie* de marche|devise* du marche|monnaie* d'echange",
        "moneda* de mercado|moneda* del mercado|divisa* del mercado|divisa* de mercado",
        "moeda* de mercado|moeda* do mercado",
        "市場通貨|市場の通貨|市場での通貨",
        "市场货币|市场的货币|市场通货",
    ),
    "currency": ("*wahrung*", "monnaie*|devise*", "moneda*|divisa*", "moeda*", "通貨", "货币"),
    "economy": ("*wirtschaft*|*okonomie*", "econom*", "econom*", "econom*", "経済", "经济"),
    "resource": ("*ressource*|*rohstoff*", "ressource*", "recurso*", "recurso*", "資源", "资源"),
    "production": ("*produktion*", "production*", "produccion*", "producao", "生産", "生产"),
    "produce": (
        "produzier*|herstell*|herzustell*",
        "produire|produis*|fabriqu*",
        "produc*|produz*|fabric*",
        "produz*|fabric*",
        "生産する|生産量",
        "生产更多|产量",
    ),
    "energy": (
        "*energie*",
        "energ*",
        "energ*",
        "energ*",
        "エネルギー|エネルギ",
        "能量|能量币|能源|电力",
    ),
    "mineral": (
        "*mineral*",
        "minerai*|minerau*",
        "mineral*",
        "miner*",
        "鉱物|ミネラル|鉱石",
        "矿物|矿石|矿",
    ),
    "alloy": ("*legierung*", "alliage*", "aleacion*", "liga|ligas|liga metal*", "合金", "合金"),
    "consumer goods": (
        "konsumgut*",
        "biens de consommation",
        "bienes de consumo",
        "bens de consumo",
        "消費財",
        "消费品",
    ),
    "food": (
        "*nahrung*|lebensmittel*",
        "nourriture*|alimentation",
        "comida*|alimento*",
        "comida*|alimento*",
        "食料|食糧",
        "食物|粮食",
    ),
    "influence": ("*einfluss*", "influence*", "influencia*", "influencia*", "影響力", "影响力"),
    "unity": (
        "einigkeit*|einheit",
        "unite|cohesion",
        "unidad|cohesion",
        "unidade|coesao",
        "統合力|ユニティ|統合",
        "凝聚力|团结",
    ),
    "stockpile": (
        "*lager*|vorrat*|vorrate*|speicher*",
        "stock*|reserve* pleine*|reserve* d'energ*",
        "reserva*|almacen*|deposito*",
        "estoque*|armazen*|reserva*",
        "備蓄|貯蔵|ストック|倉庫",
        "库存|储备|仓库|储量|存量",
    ),
    "surplus": (
        "*uberschuss*",
        "excedent*|surplus",
        "excedent*|superavit*|sobrante*",
        "excedent*|superavit*|sobra|sobras",
        "余剰|余り|余った",
        "盈余|过剩|剩余|富余",
    ),
    "deficit": (
        "*defizit*|mangel*",
        "deficit*|penurie*",
        "deficit*|escasez",
        "deficit*",
        "赤字",
        "赤字|短缺",
    ),
    "running out": (
        "geh* aus|ausgeh*|gehen mir|knapp*",
        "a court|manqu*|epuis*",
        "quedando sin|quedo sin|agot*|falta*",
        "ficando sem|falta*|acabando|esgot*",
        "足りな|枯渇|底をつ",
        "不够|耗尽|用光|见底|短缺|不足",
    ),
    "reserve": ("*reserve*", "reserve*", "", "", "予備", "后备"),
    "operational reserve": (
        "betriebsreserve*|einsatzreserve*|operative* reserve*",
        "reserve* operationnelle*",
        "reserva* operativa*|reserva* operaciona*",
        "reserva* operaciona*",
        "作戦備蓄|運用備蓄",
        "作战储备|行动储备|运营储备",
    ),
    "policy": (
        "*richtlinie*|*politik|*regelung*",
        "politique*",
        "politica|politicas",
        "politica|politicas",
        "政策|ポリシー|方針",
        "政策|方针",
    ),
    "edict": ("*edikt*|erlass*", "edit|edits", "edicto*", "edito|editos", "布告|勅令", "法令|敕令"),
    "income": (
        "*einkommen*|einnahme*",
        "revenu*",
        "ingreso*|ganancia*",
        "renda|receita*",
        "収入",
        "收入",
    ),
    "cost": (
        "kost*|*kosten*",
        "cout*",
        "cuesta|cuestan|coste|costes|costo*",
        "custo|custos|custa|custam",
        "コスト|費用|かかる|必要な影響力",
        "成本|花费|消耗|需要多少影响力|要多少影响力|花多少",
    ),
    "branch office": (
        "zweigstelle*|filiale*|niederlassung*|zweigniederlassung*",
        "succursale*|filiale*|bureau* annexe*",
        "sucursal*|filial|filiales",
        "filial|filiais|sucursa*|escritorio* regiona*",
        "支社|支店|支部",
        "分部|分公司|分支机构|办事处",
    ),
    "corporate": (
        "*konzern*",
        "entreprise*|corporati*",
        "corporativ*|corporacion*",
        "corporativ*|corporacao|corporacoes",
        "企業|会社",
        "企业|公司",
    ),
    "megacorporation megacorp": (
        "megakonzern*|megacorp*",
        "megacorpo*|mega-corpo*|megacorp",
        "megacorp*",
        "megacorp*",
        "巨大企業|メガコーポ|メガコープ|メガコーポレーション",
        "巨型企业|巨企",
    ),
    "slave market": (
        "sklavenmarkt*",
        "marche* aux esclaves",
        "mercado* de esclavos",
        "mercado* de escravos",
        "奴隷市場",
        "奴隶市场",
    ),
    "trade logistics": (
        "handelslogistik*",
        "logistique* commercia*",
        "logistica* comercia*",
        "logistica* comercia*",
        "交易物流",
        "贸易物流",
    ),
    "logistics": (
        "*logistik*",
        "logistique*",
        "logistica*",
        "logistica*",
        "兵站|物流",
        "后勤|物流",
    ),
    "subsidy": (
        "subvention*",
        "subvention*",
        "subsidio*|subvencion*",
        "subsidio*",
        "補助金",
        "补贴",
    ),
    "living metal": (
        "lebend* metall*",
        "metal vivant",
        "metal vivo",
        "metal vivo",
        "リビングメタル|生体金属",
        "活体金属",
    ),
    "zro": ("zro", "zro", "zro", "zro", "ズロ", "兹罗"),
    # Colonies and pops
    "population": (
        "*bevolkerung*|*population*",
        "population*",
        "poblacion*",
        "populac*",
        "人口",
        "人口",
    ),
    "population growth": (
        "bevolkerungswachstum*|pop-wachstum*|popwachstum*|wachstum meiner bevolkerung|wachstum der bevolkerung|wachstum meiner pops",
        "croissance de la population|croissance demographique|croissance de ma population|croissance des pops|croissance de mes pops",
        "crecimiento de la poblacion|crecimiento de mi poblacion|crecimiento poblacional|crecimiento demografico|crecimiento de pops|crecimiento de los pops",
        "crescimento da populacao|crescimento populaciona*|crescimento da minha populacao|crescimento de pops|crescimento dos pops|crescimento demografico",
        "人口増加|人口成長|人口の増加|人口の成長|人口が増える|人口を増や|POPの成長|POP成長|POPの増加",
        "人口增长|人口增速|人口成长|人口的增长|人口增加",
    ),
    "growth": (
        "*wachstum*",
        "croissance*",
        "crecimiento*",
        "crescimento*",
        "成長|増加",
        "增长|增速",
    ),
    "grow": (
        "wachsen|wachst",
        "croitre|grandir",
        "crecer|crezca*|crece",
        "crescer|cresca*|cresce",
        "増える",
        "长得",
    ),
    "pop": (
        "pops|pop",
        "pops|pop",
        "pops|pop",
        "pops|pop",
        "pops|pop|住民",
        "人口单位|居民|pops|pop",
    ),
    "workforce": (
        "arbeitskraft*",
        "main-d'oeuvre|main d'oeuvre",
        "mano de obra|fuerza laboral",
        "mao de obra|mao-de-obra|forca de trabalho",
        "労働力",
        "劳动力",
    ),
    "job": (
        "job|jobs|arbeitsplatz*|arbeitsplatze*|beruf*",
        "emploi*|metier*|poste|postes",
        "empleo*|trabajo*",
        "emprego*|trabalho*",
        "職業|仕事|職",
        "岗位|工作|职业",
    ),
    "unemployed": (
        "*arbeitslos*|ohne job|ohne jobs|ohne arbeit",
        "chomage|au chomage|chomeu*|sans emploi*|sans travail",
        "desemplead*|en paro|sin trabajo|sin empleo|desempleo|parado|parados",
        "desempregad*|sem emprego|sem trabalho|desemprego",
        "失業|無職|職がな|仕事がな",
        "失业|没工作|没有工作|没活干|无业",
    ),
    "colony": (
        "*kolonie*",
        "colonie*",
        "colonia|colonias",
        "colonia|colonias",
        "植民地|コロニー|入植地",
        "殖民地",
    ),
    "colony establishment": (
        "kolonisier*|besiedel*",
        "colonis*",
        "coloniz*",
        "coloniz*",
        "植民する|入植",
        "殖民",
    ),
    "planet": ("*planet*", "planete*", "planeta*", "planeta*", "惑星", "行星|星球"),
    "capital": ("hauptstadt*|hauptwelt*", "capitale*", "capital", "capital", "首都", "首都"),
    "habitat": (
        "habitat*",
        "habitat*",
        "habitat*",
        "habitat*",
        "居住地|ハビタット|軌道居住",
        "轨道居住站|居住站",
    ),
    "housing": (
        "*wohnraum*|wohnung*",
        "logement*",
        "vivienda*|alojamiento*",
        "moradia*|habitacao|alojamento*",
        "住居|住宅",
        "住房",
    ),
    "amenities": (
        "annehmlichkeit*|dienstleistung*",
        "commodite*|agrement*",
        "servicios|comodidad*",
        "comodidad*|amenidade*",
        "快適度|アメニティ",
        "舒适度|便利设施",
    ),
    "habitability": (
        "bewohnbarkeit*",
        "habitabilite",
        "habitabilidad",
        "habitabilidade",
        "居住性|居住適性",
        "宜居性|宜居度",
    ),
    "district": (
        "*bezirk*|*distrikt*",
        "quartier*|district*",
        "distrito*",
        "distrito*",
        "区域|地区|区画",
        "区划|区域",
    ),
    "specialization": (
        "*spezialisier*",
        "specialis*",
        "especializ*",
        "especializ*",
        "特化|専門化",
        "专精|专业化|特化",
    ),
    "building": (
        "gebaude*",
        "batiment*",
        "edificio*",
        "edificio*|construcoes|predio*",
        "建造物|建物|施設",
        "建筑|建筑物",
    ),
    "build": (
        "bauen|baue|bau|errichte*|gebaut|baut",
        "construi*|batir*",
        "constru*",
        "constru*|fazer um|fazer o",
        "建設|建て|建造|作る|造る",
        "建造|建设|修建|造|建",
    ),
    "stability": (
        "*stabilitat*|instabil*",
        "stabilite|instab*",
        "estabilidad|inestab*|inestable*|estable|estables|estabiliz*",
        "estabilidade|instav*|estav*",
        "安定度|安定性|安定",
        "稳定度|稳定性|稳定|动荡|不稳",
    ),
    "happiness": (
        "*zufriedenheit*|glucklich*|gluck|zufrieden*|*zufrieden*",
        "bonheur|heureu*|satisfaction|mecontent*|malheureu*",
        "felicidad|felices|feliz|infeli*|descontent*",
        "felicidade|felizes|feliz|infeli*|descontent*|insatisfeit*",
        "幸福度|幸福|不満|不幸",
        "幸福度|幸福|满意度|开心|高兴|不满",
    ),
    "crime": (
        "kriminalitat*|verbrech*",
        "criminalite|crime*|delinquance",
        "crimen*|delito*|criminalidad|delincuencia",
        "crime*|criminalidade",
        "犯罪",
        "犯罪",
    ),
    "migration": (
        "*migration*|*wanderung*",
        "migrat*|migration*|immigra*|emigra*",
        "migra*|inmigra*",
        "migra*|imigra*",
        "移民|移住",
        "移民|迁移|迁徙",
    ),
    "migration treaty": (
        "migrationsabkomm*|migrationsvertrag*|migrationsvertrage*|migrationspakt*",
        "traite* de migration*|traite* migratoire*|accord* de migration*|pacte* de migration*|accord* migratoire*",
        "tratado* de migracion*|tratado* migratorio*|acuerdo* de migracion*|acuerdo* migratorio*|pacto* de migracion|pacto* migratorio*",
        "tratado* de migrac*|tratado* migratorio*|acordo* de migrac*|acordo* migratorio*|pacto* de migracao",
        "移民条約|移住条約|移民協定|移住協定",
        "移民条约|移民协定|移民协议|迁移条约",
    ),
    "treaty": (
        "abkommen|vertrag*|vertrage*",
        "traite|traites|accord|accords",
        "tratado*|acuerdo*",
        "tratado*|acordo*",
        "条約|協定",
        "条约|协定|协议",
    ),
    "pact": ("*pakt|*pakte", "pacte*", "pacto*", "pacto*", "協約", "盟约"),
    "species": (
        "spezies|*spezies|arten|rasse*",
        "espece*|race|races",
        "especie*|raza*",
        "especie*|raca|racas",
        "種族|種",
        "物种|种族",
    ),
    "assimilate": ("assimili*|assimilation*", "assimil*", "asimil*", "assimil*", "同化", "同化"),
    "enslave": (
        "versklav*",
        "asserv*|reduire en esclavage|mettre en esclavage|en esclavage",
        "esclaviz*",
        "escraviz*",
        "奴隷化|奴隷にす|奴隷にし|奴隷に",
        "奴役|变成奴隶|当奴隶",
    ),
    "slave slavery": ("sklav*", "esclav*", "esclav*", "escrav*", "奴隷", "奴隶"),
    "purge": (
        "sauber*|purge*|auslosch*",
        "purge*",
        "purga*",
        "purga*|expurg*",
        "浄化|粛清",
        "净化|清洗|灭绝",
    ),
    "clone": (
        "klon*|*klon*",
        "clone|clones|clonage",
        "clon|clones|clonacion",
        "clone|clones|clonagem",
        "クローン",
        "克隆",
    ),
    "necrophage": (
        "nekrophag*",
        "necrophage*",
        "necrofag*",
        "necrofag*",
        "ネクロファージ",
        "食尸|噬尸",
    ),
    "robot": ("robot*", "robot*", "robot*", "robo|robos|robotic*", "ロボット", "机器人"),
    "assembly": (
        "montage*",
        "assemblage*",
        "ensamblaje*|ensamblado",
        "montagem*",
        "組立|組み立て",
        "组装",
    ),
    "nerve stapling": (
        "nervenklammer*|neural* klammer*",
        "agrafage* nerveux|agrafage* neural*",
        "grapado* nervioso|grapado* neural*",
        "grampeamento* nerv*|grampeamento* neural*",
        "神経ステープル",
        "神经钉|神经切除|神经缝合",
    ),
    "terraform": (
        "terraform*",
        "terraform*",
        "terraform*",
        "terraform*",
        "テラフォーミング|テラフォーム|惑星改造",
        "地貌改造|环境改造|改造成|地球化|行星改造|改造",
    ),
    "gaia world": (
        "gaia-welt*|gaiawelt*|gaia welt*|gaia-planet*|gaiaplanet*",
        "monde* gaia|monde* de gaia|planete* gaia|monde* de type gaia",
        "mundo* gaia|planeta* gaia",
        "mundo* gaia|planeta* gaia",
        "ガイア惑星|ガイアワールド|ガイア型惑星|ガイア世界|ガイア",
        "盖亚世界|盖亚星球|盖亚行星|盖亚",
    ),
    "hot world": (
        "heiss* welt*",
        "monde* chaud*",
        "mundo* calido*|mundo* caliente*",
        "mundo* quente*",
        "高温惑星",
        "高温世界",
    ),
    "volcanic": ("vulkan*", "volcani*", "volcanic*", "vulcanic*", "火山", "火山"),
    "ecumenopolis": (
        "okumenopolis|ecumenopolis",
        "ecumenopole*|oecumenopole*",
        "ecumenopolis",
        "ecumenopolis|ecumenopole*",
        "エキュメノポリス|都市惑星",
        "城市星球|环球都市|都市星球",
    ),
    "infernal": (
        "infernal*",
        "infernal*|infernau*",
        "infernal*",
        "inferna*",
        "インファーナル|地獄",
        "炼狱|地狱",
    ),
    # Research and progression
    "research": (
        "*forsch*",
        "recherche*|rechercher",
        "investigacion*|investigar|investig*",
        "pesquisa*",
        "研究",
        "科研|研究",
    ),
    "technology": (
        "*technologie*|*technik*",
        "technolog*",
        "tecnolog*",
        "tecnolog*",
        "技術|テクノロジー|テック",
        "科技|技术",
    ),
    "science": ("*wissenschaft*", "science*|scientifique*", "ciencia*", "ciencia*", "科学", "科学"),
    "scientist": (
        "wissenschaftler*",
        "scientifique* leaders",
        "cientifico*",
        "cientista*",
        "科学者",
        "科学家",
    ),
    "output": (
        "*ausstoss*|*output*|ertrag*",
        "rendement*|production de",
        "rendimiento*|produccion de",
        "rendimento*|producao de",
        "産出量|産出|アウトプット",
        "产出|产量",
    ),
    "focus": (
        "fokus*|reichsfokus*|schwerpunkt*",
        "focalis*|priorite imperiale",
        "enfoque*",
        "foco|focos",
        "フォーカス|重点",
        "焦点|重心",
    ),
    "situation log": (
        "situationslog*",
        "journal des situations",
        "registro de situaciones",
        "registro de situacoes",
        "状況ログ",
        "局势日志",
    ),
    "empire size": (
        "reichsgrosse*|imperiumsgrosse*|imperiengrosse*|grosse meines reiches|grosse meines imperiums|grosse des reiches|grosse des imperiums",
        "taille* de l'empire|taille* d'empire|taille* de mon empire|taille* imperiale",
        "tamano* del imperio|tamano* de imperio|tamano* de mi imperio|tamano* imperial",
        "tamanho* do imperio|tamanho* de imperio|tamanho* do meu imperio|tamanho* imperial",
        "帝国規模|帝国の規模|帝国サイズ|帝国の大きさ",
        "帝国规模|帝国的规模|帝国大小",
    ),
    "size": ("", "taille*", "tamano*", "tamanho*", "規模|サイズ", "规模|大小"),
    "empire": (
        "reich|reiche|reichs|reiches|imperium|imperien|imperiums",
        "empire*",
        "imperio*",
        "imperio*",
        "帝国",
        "帝国",
    ),
    "ascension perk": (
        "aufstiegsvorteil*|aufstiegsperk*|aufstiegs-perk*|aufstiegsbonus*|ascension-perk*|ascension perk*",
        "atout* d'ascension|avantage* d'ascension|perk* d'ascension|bonus d'ascension",
        "ventaja* de ascension|beneficio* de ascension|perk* de ascension|mejora* de ascension",
        "vantage* de ascensao|beneficio* de ascensao|perk* de ascensao|perk* da ascensao|bonus de ascensao",
        "アセンションパーク|アセンション・パーク|アセンションの特典|昇天パーク|昇華パーク",
        "飞升天赋|飞升特权|飞升perk|飞升特质",
    ),
    "perk": ("perk*", "atout*", "perk*", "perk*", "パーク|特典", "天赋"),
    "ascension": (
        "aufstieg*|ascension*",
        "ascension*",
        "ascension*",
        "ascensao|ascensoes",
        "アセンション|昇天|昇華",
        "飞升",
    ),
    "tradition": ("*tradition*", "tradition*", "tradicion*", "tradic*", "伝統", "传统"),
    "psionic": (
        "*psionisch*|psi*|psionik*",
        "psionique*|psi",
        "psionic*|psi",
        "psionic*|psi",
        "サイオニック|超能力",
        "灵能",
    ),
    "psionic ascension": (
        "psionisch* aufstieg*|psi-aufstieg*",
        "ascension psionique|voie psionique",
        "ascension psionica|camino psionico",
        "ascensao psionica|caminho psionico",
        "サイオニック・アセンション|サイオニックアセンション|サイオニック昇天",
        "灵能飞升|灵能路线",
    ),
    "shroud": (
        "schleier*",
        "voile|linceul",
        "velo|mortaja|sudario",
        "mortalha|veu|sudario",
        "シュラウド",
        "虚境",
    ),
    "covenant": (
        "pakt mit*|bundnis* mit dem schleier|pakt mit einem*|pakt mit dem schleier",
        "alliance* du voile|pacte avec un protecteur|pacte avec un patron",
        "convenio*|pacto con un patron",
        "pacto da mortalha|pacto com um patrono",
        "誓約|盟約",
        "圣约|契约|盟约|缔结盟约",
    ),
    "cybernetic": (
        "*kybernet*|*cybernet*|cyborg*",
        "cybernetique*|cyborg*",
        "cibernetic*|cyborg*",
        "cibernetic*|ciborgue*|cyborg*",
        "サイバネティック|サイバネティクス|サイボーグ|機械化",
        "义体|赛博|控制论|机械飞升",
    ),
    "cybernetic ascension": (
        "kybernetisch* aufstieg*|cybernetisch* aufstieg*|kybernetik-aufstieg*|cyber-aufstieg*",
        "ascension cybernetique|voie cybernetique",
        "ascension cibernetica|camino cibernetico",
        "ascensao cibernetica|caminho cibernetico",
        "サイバネティック・アセンション|サイバネティックアセンション|サイバネ昇天",
        "义体飞升|赛博飞升|控制论飞升|机械飞升",
    ),
    "genetic biomorphosis": (
        "biomorph*|genetisch*",
        "biomorph*|genetique*",
        "biomorf*|genetic*",
        "biomorf*|genetic*",
        "バイオモーフォシス|遺伝子",
        "基因飞升|生物飞升|基因",
    ),
    "virtual": ("virtuell*", "virtuel*", "virtual*", "virtua*", "バーチャル|仮想", "虚拟"),
    "automate": (
        "automatisier*|auf auto*|automatik*",
        "automatis*|en auto*|pilotage auto*|automatique*",
        "automatiz*|en auto*|en modo auto*",
        "automatiz*|no auto*|em modo auto*",
        "自動化|自動探索|オート|自動",
        "自动化|自动",
    ),
    "explore": (
        "erkund*|explor*",
        "explor*",
        "explor*",
        "explor*",
        "探索|探査|探検",
        "探索|探险|探查|勘探",
    ),
    "astral rift": (
        "astralriss*|astral* riss*|astralspalt*|astral* spalt*",
        "faille* astrale*|fissure* astrale*|rift* astra*",
        "grieta* astral*|fisura* astral*|falla* astral*",
        "fenda* astra*|rift* astra*|fissura* astra*",
        "アストラルリフト|アストラル・リフト|星界の裂け目|次元の裂け目",
        "星界裂隙|星界裂缝|星界裂谷|裂隙|裂缝|星界裂痕",
    ),
    "megastructure": (
        "*megastruktur*|megabaut*|megabau*",
        "megastructure*|mega-structure*",
        "megaestructura*|megastructura*",
        "megaestrutura*",
        "巨大構造物|メガストラクチャー|メガストラクチャ|メガスト",
        "巨型结构|巨构|巨型建筑|巨型工程",
    ),
    "gateway": (
        "gateway*|sternentor*",
        "portail*",
        "portal|portales",
        "portal|portais",
        "ゲートウェイ",
        "星门",
    ),
    "colossus": ("koloss*", "colosse*", "coloso*", "colosso*", "コロッサス|巨像", "巨像|歼星舰"),
    "stellar cannon": (
        "sternkanone*|stellare kanone*|stellarkanone*",
        "canon stellaire",
        "canon estelar",
        "canhao estelar",
        "恒星砲|ステラキャノン",
        "恒星炮",
    ),
    "agenda": (
        "*agenda*",
        "agenda*|programme du conseil",
        "agenda*",
        "agenda*",
        "アジェンダ|議題",
        "议程",
    ),
    "achievement": (
        "*errungenschaft*|erfolge",
        "succes",
        "logro|logros",
        "conquistas",
        "実績",
        "成就",
    ),
    # Politics
    "faction": (
        "*fraktion*",
        "faction*",
        "faccion*",
        "faccao|faccoes|faccio*|facoes",
        "派閥",
        "派系|派别",
    ),
    "promote": (
        "forder*|befurwort*|begunstig*|bevorzug*|unterstutz*|promote*",
        "promouv*|favoris*|soutenir|encourag*|soutien*|promotion",
        "promov*|promocion*|favorec*|apoy*|fomentar",
        "promov*|favorec*|apoi*|incentiv*",
        "支援|促進|奨励|推進|推す|後押し",
        "支持|扶持|推广|提拔|扶植",
    ),
    "ethics": (
        "ethik*|ethos|gesinnung*",
        "ethique*|ethos",
        "etica|eticas|principios eticos|ethos|ideales",
        "etica|eticas|ethos",
        "志向|エトス|倫理|思想",
        "思潮|道德|伦理",
    ),
    "attraction": (
        "*anziehung*|attraktivitat*",
        "attrait*|attraction*",
        "atraccion*",
        "atrac*",
        "誘引|魅力",
        "吸引力",
    ),
    "ideology": (
        "*ideologie*",
        "ideolog*",
        "ideolog*",
        "ideolog*",
        "イデオロギー",
        "意识形态|理念",
    ),
    "found": (
        "grunden|grundung*|gegrundet|ins leben ruf*",
        "fonder|fondation*|fondateur*",
        "fundar|fundacion*|fundado*",
        "fundar|fundacao|fundado*",
        "創設|設立|創始|立ち上げ",
        "创立|建立|创建|创办",
    ),
    "willpower": (
        "willenskraft*|willensstarke*",
        "volonte",
        "voluntad|fuerza de voluntad",
        "forca de vontade",
        "意志力|ウィルパワー",
        "意志力|意志",
    ),
    "momentum": (
        "momentum*|schwung*|dynamik*|impuls*",
        "elan|dynamique*|momentum|impulsion*",
        "impulso*|inercia|momentum",
        "impeto|impulso*|momentum|embalo",
        "勢い|モメンタム|推進力",
        "势头|动量|动能",
    ),
    "tenet": (
        "glaubenssatz*|grundsatz*|grundsatze*|lehrsatz*",
        "precepte*|dogme*",
        "precepto*|dogma*",
        "preceito*|dogma*",
        "教義信条|信条|教理",
        "信条|教条",
    ),
    "directive": (
        "direktive*",
        "directive*",
        "directiv*|directriz|directrices",
        "diretiv*|diretriz*",
        "指令|ディレクティブ",
        "指令",
    ),
    "religion": ("religion*", "religion*", "religion*", "religi*", "宗教", "宗教"),
    "instinct": ("instinkt*", "instinct*", "instinto*", "instinto*", "本能", "本能"),
    "galactic hall": (
        "galaktisch* halle*",
        "salle* galactique*|hall* galactique*",
        "salon* galactic*|sala* galactic*",
        "salao galactic*|saloes galactic*|sala* galactic*",
        "銀河ホール|銀河の殿堂|銀河会館",
        "银河大厅|银河殿堂|星海大厅",
    ),
    "force of will": (
        "macht des willens|kraft des willens",
        "force de volonte|force de la volonte|puissance de la volonte",
        "poder de la voluntad",
        "poder da vontade",
        "意志の力",
        "意志之力|意志的力量",
    ),
    "ambition": (
        "ambition*|ehrgeiz*",
        "ambition*",
        "ambicion*",
        "ambic*",
        "野望|野心",
        "野心|雄心",
    ),
    "victory": ("*sieg|siegpunkt*", "victoire*", "victoria*", "vitoria*", "勝利", "胜利"),
    "cultural envoy": (
        "kulturgesandt*|kulturell* gesandt*",
        "emissaire* culturel*|envoye* culturel*|cultural envoy*",
        "enviado* cultural*|emisario* cultural*",
        "enviado* cultura*|emissario* cultura*",
        "文化使節|文化特使",
        "文化使节|文化特使",
    ),
    "culture worker": (
        "kulturarbeiter*|kulturschaffend*|kulturell* arbeiter*",
        "travailleur* culturel*|agent* culturel*|travailleur* de la culture|acteur* culturel*",
        "trabajador* cultural*|trabajador* de la cultura|empleo* de cultura|empleo* cultural*|trabajador* de cultura",
        "trabalhador* cultura*|trabalhador* da cultura|agente* cultura*|emprego* de cultura",
        "文化労働者|文化人|文化従事者|カルチャーワーカー",
        "文化工作者|文化工人|文化岗位|文化工作|文化从业者",
    ),
    "culture": ("kultur*", "cultur*", "cultur*", "cultur*", "文化", "文化"),
    "council": (
        "rat|reichsrat*|regierungsrat*|ratssitz*|ratsmitglied*",
        "conseil|conseils|conseiller*",
        "consejo*|consejero*",
        "conselho*|conselheir*",
        "評議会|カウンシル",
        "内阁|议会|理事会|顾问团|评议会|评议员",
    ),
    "council seat": (
        "ratssitz*|ratsposten*|ratsplatz*|ratsplatze*|sitz im rat|platz im rat|sitz* im reichsrat|platze im rat|sitze im rat|platz* im rat",
        "siege* au conseil|siege* du conseil|siege* de conseil|poste* au conseil|place* au conseil|places de conseiller*|place* de conseiller*|places au conseil|places dans le conseil",
        "puesto* del consejo|puesto* en el consejo|puesto* de consejo|asiento* del consejo|asiento* en el consejo|plaza* del consejo|plaza* en el consejo|asientos en el consejo|asiento* de consejer*",
        "assento* do conselho|assento* no conselho|vaga* do conselho|vaga* no conselho|cadeira* no conselho|cadeira* do conselho|lugar* no conselho|assento* de conselheir*",
        "評議会の席|評議会席|評議会の議席|評議会議席|評議会の枠|評議会枠|評議会ポスト|評議員",
        "内阁席位|内阁位置|议会席位|议会的席位|议会位置|内阁的席位|内阁职位|评议会席位",
    ),
    "seat": ("sitz|sitze", "", "asiento*", "assento*", "議席|席", "席位"),
    "leader": (
        "anfuhrer*|*fuhrer*|leader*",
        "dirigeant*|leader*|chef|chefs",
        "lider|lideres|dirigente*",
        "lider|lideres",
        "指導者|リーダー",
        "领袖|领导人|领导者",
    ),
    "recruit": (
        "rekrutier*|anwerb*|anheuer*|einstellen",
        "recrut*|embauch*|engager",
        "reclut*|contrat*",
        "recrut*|contrat*",
        "雇用|採用|雇う|雇え|募集|登用",
        "招募|雇佣",
    ),
    "diplomacy": (
        "*diplomat*",
        "diplomat*",
        "diplomac*|diplomatic*",
        "diplomac*|diplomatic*",
        "外交",
        "外交",
    ),
    "envoy": (
        "gesandt*|*gesandt*",
        "emissaire*|envoye|envoyes|envoyees",
        "enviado*|emisario*",
        "enviado*|emissario*",
        "使節|特使",
        "使节|特使|外交官",
    ),
    "federation": ("*foderation*", "federation*", "federacion*", "federac*", "連邦", "联邦"),
    "alliance": (
        "allianz*|bundnis*",
        "alliance*",
        "alianza*",
        "alianca*",
        "同盟",
        "同盟|结盟|联盟",
    ),
    "galactic community": (
        "galaktisch* gemeinschaft*",
        "communaute* galactique*",
        "comunidad* galactic*",
        "comunidade* galactic*",
        "銀河コミュニティ|銀河共同体",
        "星海共同体|银河共同体",
    ),
    "defender galaxy": (
        "verteidiger der galaxis",
        "defenseur de la galaxie",
        "defensor de la galaxia",
        "defensor da galaxia",
        "銀河の守護者|銀河の防衛者",
        "银河捍卫者|银河守护者",
    ),
    "vassal": (
        "*vasall*",
        "vassa*",
        "vasall*",
        "vassal*",
        "属国|従属国|臣下|従属|隷属",
        "附庸|属国|臣属",
    ),
    "subject": (
        "unterworf*|untertan*",
        "assujett*|sujet|sujets",
        "sometid*|subdito*",
        "submetid*|subjugad*|sudito*",
        "従属国家",
        "附属国",
    ),
    "overlord": (
        "oberherr*|lehnsherr*",
        "suzerain*",
        "senor supremo|soberano|senor feudal",
        "suserano*",
        "宗主国|宗主",
        "宗主",
    ),
    "subjugation": (
        "unterwerf*|unterjoch*",
        "soumettre|soumission|subjug*",
        "subyug*|someter*|sometimiento",
        "subjug*|submeter*",
        "服属",
        "臣服",
    ),
    "espionage": (
        "*spion*",
        "espion*",
        "espion*|espia*",
        "espion*|espia*",
        "諜報|スパイ",
        "谍报|间谍",
    ),
    "intel": (
        "aufklarung*|geheimdienst*",
        "renseignement*",
        "inteligencia",
        "inteligencia",
        "インテル",
        "情报",
    ),
    "relations": (
        "beziehung*",
        "relations|relation",
        "relacion*",
        "relac*|relacoes",
        "関係",
        "关系",
    ),
    "border": (
        "grenze|grenzen",
        "frontiere*",
        "frontera*",
        "fronteira*",
        "国境|境界",
        "边境|边界|国境",
    ),
    "first contact": (
        "erstkontakt*",
        "premier* contact*",
        "primer* contacto*",
        "primeiro* contato*",
        "ファーストコンタクト|初接触",
        "首次接触|第一次接触",
    ),
    "authoritarian": (
        "autoritar*",
        "autoritaire*",
        "autoritari*",
        "autoritari*",
        "権威主義",
        "威权",
    ),
    "xenophobe": ("xenophob*", "xenophob*", "xenofob*", "xenofob*", "排他主義|排他", "排外"),
    "spiritualist": (
        "spiritualis*",
        "spiritualis*",
        "espiritualis*",
        "espiritualis*",
        "精神主義",
        "唯心",
    ),
    "militarist": ("militarist*", "militarist*", "militarist*", "militarist*", "軍国主義", "军国"),
    # Empire types
    "hive mind": (
        "schwarmbewusst*|schwarmintelligenz*|schwarmgeist*|schwarmverstand*|hive mind*|hivemind*",
        "esprit* de ruche|conscience* de ruche|esprit-ruche*|ruche|ruches|hivemind*",
        "mente* colmena*|mente* enjambre*|mente* de colmena|mente* colectiva*|colmena*",
        "mente* coletiva*|mente* de colmeia|mente* colmeia*|mente* enxame*|colmeia*",
        "集合意識|ハイブマインド|群体意識|集団意識|ハイヴマインド",
        "蜂巢思维|蜂巢意识|蜂巢|虫巢|格式塔虫族",
    ),
    "devouring swarm": (
        "verschlingend* schwarm*|gefrassig* schwarm*",
        "essaim* devoreur*|essaim* devorant*|nuee* devorante*|essaim* vorace*",
        "enjambre* devorador*|enjambre* voraz*",
        "enxame* devorador*|enxame* voraz*",
        "貪食の群れ|貪食する群れ|貪り食う群れ|貪欲な群れ|貪食",
        "吞噬蜂群|吞噬虫群|贪食虫群|吞噬者|虫群",
    ),
    "swarm": ("schwarm*", "essaim*", "enjambre*", "enxame*", "群れ|スウォーム", "蜂群"),
    "gestalt": ("gestalt*", "gestalt*", "gestalt*", "gestalt*", "ゲシュタルト", "格式塔"),
    "machine intelligence": (
        "maschinenintelligenz*",
        "intelligence* mecanique*|intelligence* de machine*|intelligence* machine*",
        "inteligencia* de maquina*|inteligencia* maquina*|inteligencia* mecanica*",
        "inteligencia* de maquina*|inteligencia* maquina*|inteligencia* mecanica*",
        "機械知性|機械知能",
        "机械智能|机器智能",
    ),
    "machine": ("maschine*", "machine*", "maquina*", "maquina*", "機械|マシン", "机械|机器"),
    "rogue servitor": (
        "abtrunnig* diener*|abtrunnig* servitor*|rogue servitor*|rogue-servitor*|dienermaschine*|dienende maschine*|dienerroboter*|diener-ki*|maschinendiener*|entartet* diener*|schurkische* diener*",
        "serviteur* devoye*|serviteur* rebelle*|serviteur* renegat*|serviteur* mecanique*|machine* serviteur*|machines-serviteur*|serviteur* robot*|servitor*|rogue servitor*",
        "servidor* rebelde*|servidor* renegado*|servidor* rogue|maquina* sirvient*|maquina* servidor*|robot* sirvient*|servidor* robot*",
        "servidor* rebelde*|servidor* renegado*|servicai*|serviçai*|maquina* servidor*|servo* rebelde*",
        "ローグサーヴィター|ローグ・サーヴィター|ローグサービター|ローグ・サービター|奉仕機械|はぐれ従者|サーヴィター|サービター",
        "失控机仆|流浪机仆|机仆|叛逆机仆|仆从机器",
    ),
    "bio-trophies": (
        "bio-trophae*|biotrophae*|bio-troph*",
        "bio-trophee*|biotrophee*|trophee* bio*|trophees organiques",
        "biotrofeo*|bio-trofeo*|trofeo* biologico*|trofeo* organico*",
        "biotrofeu*|bio-trofeu*|trofeu* biologico*|trofeu* organico*",
        "バイオトロフィー|バイオ・トロフィー|生体トロフィー|有機トロフィー",
        "生物战利品|有机奖杯|生物奖杯|有机战利品|生体奖杯|生物展品",
    ),
    "nomad nomadic": ("nomad*", "nomad*", "nomad*", "nomad*", "遊牧|ノマド|放浪民", "游牧|流浪"),
    "arkship": (
        "archenschiff*|archeschiff*|arche|archen|arkship*",
        "vaisseau*-arche*|vaisseau* arche*|arche|arches|arkship*",
        "nave* arca*|arca|arcas|arkship*",
        "nave*-arca*|nave* arca*|arca|arcas|arkship*",
        "アークシップ|アーク船|方舟",
        "方舟舰|方舟飞船|方舟船|方舟",
    ),
    "waystation": (
        "wegstation*|zwischenstation*|waystation*",
        "station* relais*|station*-relais*|relais|station* d'etape*|waystation*",
        "estacion* de paso|estacion* de escala|waystation*|parada* de paso",
        "estac* de passagem|estac* de parada|waystation*|posto* de parada|entreposto*",
        "ウェイステーション|中継基地|中継ステーション|中継所|宿場",
        "驿站|中继站|补给站|途经站",
    ),
    "wayline": (
        "weglinie*",
        "ligne* de passage",
        "linea* de paso",
        "linha* de passagem",
        "ウェイライン",
        "航路",
    ),
    "contract": (
        "auftrag*|kontrakt*",
        "contrat|contrats",
        "contrato*",
        "contrato*",
        "契約|依頼",
        "合同|合约",
    ),
    "cryo pod": (
        "kryokapsel*|kryo*",
        "cryocapsule*|cryo*|capsule* cryo*",
        "criocapsula*|crio*|capsula* crio*",
        "criocapsula*|crio*|capsula* crio*",
        "コールドスリープ|冷凍ポッド|クライオ|冷凍睡眠",
        "低温舱|冷冻舱|冷冻|休眠舱",
    ),
    "knights toxic god": (
        "ritter des toxischen gottes",
        "chevaliers du dieu toxique",
        "caballeros del dios toxico",
        "cavaleiros do deus toxico",
        "毒神の騎士|有毒神の騎士",
        "剧毒之神骑士|毒神骑士",
    ),
    "ideology found": (
        "",
        "",
        "",
        "",
        "イデオロギーって作る|イデオロギーを作|イデオロギーを立ち上げ",
        "建个意识形态|建意识形态|建一个意识形态|建立意识形态|建立自己的意识形态",
    ),
    "automation": (
        "*automatisierung*",
        "automatisation*",
        "automatizacion*",
        "automatizacao|automacao",
        "",
        "",
    ),
    "over": (
        "uberschreit*|ubersteig*",
        "depass*",
        "supero|supera|superas|superamos|superan|supere|superar|superando|superado|exced*|sobrepas*",
        "ultrapass*|exced*|passo da|passar da",
        "超え|超過",
        "超出|超过",
    ),
    "citadel": (
        "*zitadelle*",
        "citadelle*",
        "ciudadela*",
        "cidadela*",
        "シタデル|城塞",
        "星堡|堡垒",
    ),
    "pirate": (
        "pirat*",
        "pirate|pirates|piraterie",
        "pirata*|pirateria",
        "pirata*|pirataria",
        "海賊",
        "海盗",
    ),
    "patron": (
        "schutzpatron*|patron|patrons|schutzherr*",
        "protecteur|protecteurs",
        "patron|patrones",
        "patrono*",
        "後援者|パトロン|守護者",
        "庇护者|庇护神|恩主",
    ),
    "logistic ship": (
        "logistikschiff*|versorgungsschiff*",
        "vaisseau* logistique*|vaisseau* de logistique",
        "nave* logistic*|nave* de logistica",
        "nave* logistic*|nave* de logistica",
        "兵站艦|補給艦|兵站船",
        "后勤舰|后勤船|补给舰",
    ),
    "loyal": ("loyal*", "loyal*|loyaux", "leal*", "leal|leais|lealdade", "忠誠|忠実", "忠诚"),
    "conserve": (
        "sparen|einspar*",
        "economiser|preserver",
        "ahorr*",
        "economizo|economizar|poupar|poupo",
        "節約|温存",
        "节省|节约",
    ),
    "war exhaustion": (
        "kriegsmudigkeit*|kriegserschopfung*",
        "epuisement de guerre|lassitude de guerre",
        "agotamiento belico|agotamiento de guerra|cansancio de guerra",
        "exaustao de guerra|cansaco de guerra",
        "厭戦度|厭戦|戦争疲弊",
        "厌战度|厌战|战争疲劳",
    ),
    "peace": ("frieden*", "paix", "paz", "paz", "和平|講和", "和平|议和"),
    "force of will victory": (
        "sieg durch willenskraft",
        "victoire par la force de volonte|victoire par la volonte",
        "victoria por fuerza de voluntad",
        "vitoria por forca de vontade",
        "意志の力による勝利|意志力による勝利",
        "意志力胜利",
    ),
    "conquer": ("erober*", "conquerir|conquete*", "conquist*", "conquistar", "征服", "征服"),
    "research output": ("forschungsertrag*|forschungsausstoss*", "", "", "", "", ""),
}


def _words(text: str) -> frozenset[str]:
    return frozenset(text.split())


# Words that carry the grammar of a question. They tell an English question, which
# needs no translation, from one that only shares spellings such as "war" or "die".
_ENGLISH_WORDS = _words(
    """
    and any are be can could did does for from get give had have how i if into is it its
    many much my of or our should tell than that the their them then there these they
    this to was we were what when where which who why will with would you your
    """
)
_OTHER_WORDS = _words(
    # German
    """
    aber als am an auch auf aus bei beim bin bringt da das dass dem den der des die dir
    du durch ein eine einem einen einer es etwas fast fur gibt gut habe haben hat hatte
    ich ihr im in ist jetzt kann kein keine lohnt machen macht man mehr mein meine
    meinem meinen meiner mich mir mit nach nicht noch nun nur ob oder schon sein sich
    sie sind so soll sollen sollte sollten uber um und uns unser von vor wann war warum
    was welche welchen welcher welches wenn wer werden wie wieso will wir wird wo wofur
    wozu zu zum zur
    """
    # French
    """
    a ai ai-je au aux avec avoir c ca ce ces cette comment d dans de des dois du elle en
    est et etre faire fait faut il ils j je l la le les leur ma me mes meilleur mieux
    moi mon n ne nous on ont ou par pas peut peux plus pour pourquoi puis qu quand que
    quel quelle quelles quels qui quoi s sa se ses si son sont sur t ta tes ton tu type
    un une utile vais vaut vaux veux vite vos votre vous y
    """
    # Spanish
    """
    al algo algun alguna como con conviene cual cuales cuando cuanta cuantas cuanto
    cuantos debe deberia debo del donde el ella ellos era eres esta estan estas este
    esto estoy funciona funcionan hace hacen hacer hacia hago has hay la las lo los mas
    mejor mejores merece mi mis muy necesito no nos o otra otro para pena pero por
    porque pueden puedo que quiero se ser si sin sirve sirven sobre son su sus tener
    tengo todo una unos usar ya yo
    """
    # Portuguese
    """
    ajuda ao aos as ate boa bom com compensa da dar das deveria devo do dos e ele eles
    em essa esse esta estao eu faco fazer foi isso ja mais mas melhor melhores meu meus
    minha minhas muito na nao nas nem nenhum nos num numa ou pela pelo pode porque posso
    pra pro preciso qual quais quando quanta quantas quanto quantos quero sao sem ser
    seu seus sobre sua suas tem tenho ter tudo um uma vale voce
    """
)

# Spelled the same in English and another language, so they settle nothing.
_SHARED_WORDS = _words(
    "a ai am an as con d die do fast has in me no on plus pour s so son t type was war will"
)


# English words that are also everyday words elsewhere once accents are gone:
# Portuguese "for" and "tô", French "or". They never prove a question is English.
_FOREIGN_LOOKALIKES = _words("for or to")


def _fold(text: str) -> str:
    """Lowercase and drop Latin accents, keeping Japanese voicing marks."""
    folded = []
    # "main-d'œuvre" is one letter to Unicode, but two to everyone who types it.
    text = unicodedata.normalize("NFKC", text).casefold().replace("œ", "oe").replace("æ", "ae")
    for char in text:
        base = unicodedata.normalize("NFD", char)[0]
        folded.append(base if base.isascii() else char)
    return "".join(folded).replace("\u2019", "'")


def _is_cjk(text: str) -> bool:
    return any(ord(char) > 0x2E7F for char in text)


def _wording_pattern(wording: str) -> str:
    if _is_cjk(wording):
        return re.escape(wording)
    start = "" if wording.startswith("*") else "(?<![a-z0-9])"
    end = "" if wording.endswith("*") else "(?![a-z0-9])"
    words = [
        "[a-z0-9]*".join(re.escape(part) for part in word.split("*"))
        for word in wording.strip("*").split(" ")
    ]
    return start + r"\s+".join(words) + end


# Everyday phrases that look like a game term, such as "kriege ich" ("do I get").
_NOT_TERMS = (
    # German. "Soll ich Krieg führen?" asks about war, so after "ich" only the wordings
    # that go with "get" count: "Ich krieg keine Energie".
    "krieg ich|kriege ich|ich krieg kein*|ich krieg nich*|ich krieg nix|ich krieg kaum|"
    "ich krieg nur|ich krieg zu|ich krieg mehr|ich krieg immer|ich kriege kein*|"
    "ich kriege nich*|ich kriege nix|ich kriege kaum|ich kriege nur|ich kriege zu|"
    "ich kriege mehr|ich kriege immer|kriegen|kriegt|kriegst|einen rat|rat geben|"
    "beste rat|bester rat|besten rat|guter rat|guten rat|dein rat|deinen rat|ihr rat|"
    "ihren rat|brauche rat|um rat|soll ich handeln|jetzt handeln|verlager*|"
    "arten von|kompakt*|zum gluck|gestalten|gestaltet|es handelt|handelt es|behandel*|verhandel*|"
    # French
    "comment marche|ca marche|ne marche pas|ne marche plus|reserver|marchent|un conseil|des conseils|conseils pour|au sujet de|"
    "quel conseil|quels conseils|ton conseil|tes conseils|vos conseils|bon conseil|"
    "bons conseils|meilleur conseil|meilleurs conseils|"
    # Spanish
    "a cargo|me hago cargo|hacerme cargo|hace falta|hacen falta|no logro|un consejo|algun consejo|consejos|vale la pena|"
    # Portuguese
    "um conselho|algum conselho|conselhos|vale a pena|"
    # Japanese
    "種類|艦種|各種|多種|主席|匹敵|"
    # Chinese
    "建议|封建|人造|造成|创造|如何工作|怎么工作|怎样工作|工作原理|工作方式"
)


def _build_index() -> dict[str, tuple[re.Pattern[str], tuple[str, ...]]]:
    """Group the wordings by first letter, so each position tries only a few."""
    english: dict[str, list[str]] = {}
    for term, columns in GAME_TERMS.items():
        for column in columns:
            for wording in filter(None, column.split("|")):
                terms = english.setdefault(_fold(wording), [])
                if term not in terms:
                    terms.append(term)
    for wording in _NOT_TERMS.split("|"):
        english[_fold(wording)] = []
    by_initial: dict[str, list[str]] = {}
    # Alternatives are tried in order, so the longest wording is preferred.
    for wording in sorted(english, key=lambda item: (-len(item.strip("*")), item)):
        by_initial.setdefault(wording.strip("*")[0], []).append(wording)
    return {
        initial: (
            re.compile("|".join(f"({_wording_pattern(wording)})" for wording in wordings)),
            tuple(" ".join(english[wording]) for wording in wordings),
        )
        for initial, wordings in by_initial.items()
    }


_INDEX = _build_index()
# Japanese and Chinese join English names to the next word: "Naval Capacityを増やす".
_CJK_RUN = re.compile("[\u2e80-\U0003ffff]+")
# Marks translated text, so that the rest of the same word can be dropped with it.
_USED = "\0"


def _has_grammar_of(folded: str) -> tuple[bool, bool]:
    """Tell whether a question reads as English, and whether as another language."""
    words = re.findall(r"[^\W_]+", folded)
    english = sum(
        word in _ENGLISH_WORDS and word not in _OTHER_WORDS | _FOREIGN_LOOKALIKES for word in words
    )
    other = sum(word in _OTHER_WORDS - _SHARED_WORDS for word in words)
    if _is_cjk(folded):
        return False, True
    return english > 0 and english >= other, other > 0


def to_english_game_terms(question: str) -> str:
    """Return the English game terms in a question, or an English question unchanged."""
    folded = _fold(question)
    is_english, is_other = _has_grammar_of(folded)
    if is_english:
        return question
    terms: list[str] = []
    rest: list[str] = []
    position = 0
    while position < len(folded):
        pattern, english = _INDEX.get(folded[position], (None, ()))
        match = pattern.match(folded, position) if pattern else None
        if match and match.lastindex:
            terms.append(english[match.lastindex - 1])
            rest.append(_USED)
            position = match.end()
        else:
            rest.append(folded[position])
            position += 1
    # Left-over words may be English names. Grammar words only look like English.
    terms.extend(
        word
        for word in re.findall(rf"[\w{_USED}]+", _CJK_RUN.sub(" ", "".join(rest)))
        if word.isascii() and _USED not in word and word not in _OTHER_WORDS
    )
    if not is_other:
        # A short phrase such as "War score" may be English, so keep its own words too.
        terms.insert(0, question)
    return " ".join(term for term in terms if term)
