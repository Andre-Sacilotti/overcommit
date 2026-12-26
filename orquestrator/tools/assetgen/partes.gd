## Gerado pelo gerar_asset, junto com o GLB em partes e o partes.json.
##
## O Godot importa todas as animacoes do GLB num AnimationPlayer so, que toca uma animacao por vez, e cada
## animacao importada ainda traz a pose de repouso das outras pecas: abrir a porta para o registro que girava.
## tocadores() cria um AnimationPlayer por animacao, preso na peca dela, para tudo poder tocar junto.
##
##   var anim := preload("res://<pasta do asset>/partes.gd").tocadores($Modelo)   # $Modelo = a instancia do GLB
##   anim["abrir_porta"].play("abrir_porta")             # play_backwards("abrir_porta") fecha
##   anim["girar_registro"].play("girar_registro")       # gira em laco
extends RefCounted


static func tocadores(modelo: Node) -> Dictionary:
	var out := {}
	var orig := modelo.find_child("AnimationPlayer", true, false) as AnimationPlayer
	if orig == null:
		push_warning("partes.gd: nenhum AnimationPlayer em %s" % modelo.name)
		return out
	var raiz := orig.get_node(orig.root_node)
	orig.stop()
	for nome in orig.get_animation_list():
		if nome == "RESET":
			continue
		var anim := orig.get_animation(nome).duplicate(true) as Animation
		# o importador poe em cada animacao uma trilha de 1 quadro (a pose de repouso) para cada outra peca
		# animada: fora, senao este AnimationPlayer prende as outras pecas no lugar
		for i in range(anim.get_track_count() - 1, -1, -1):
			if anim.track_get_key_count(i) <= 1:
				anim.remove_track(i)
		if anim.get_track_count() == 0:
			continue
		# (cada animacao do gerar_asset mexe numa peca so: as trilhas passam a apontar para o proprio no)
		var peca := raiz.get_node_or_null(NodePath(str(anim.track_get_path(0).get_concatenated_names())))
		if peca == null:
			continue
		for i in anim.get_track_count():
			var sub := anim.track_get_path(i).get_concatenated_subnames()
			anim.track_set_path(i, NodePath("." if sub.is_empty() else ".:" + sub))
		var lib := AnimationLibrary.new()
		lib.add_animation(nome, anim)
		var p := AnimationPlayer.new()
		p.name = "anim_" + nome
		peca.add_child(p)
		p.root_node = NodePath("..")
		p.add_animation_library("", lib)
		out[nome] = p
	return out
