<Qucs Schematic 25.1.2>
<Properties>
  <View=0,0,1600,1000,1,0,0>
  <Grid=10,10,1>
</Properties>
<Symbol>
  <.ID 15 30 SUB>
  <Line 0 -30 0 22 #000080 2 1>
  <Line 0 8 0 22 #000080 2 1>
  <Line -10 -8 20 0 #000080 2 1>
  <Line 10 -8 -10 16 #000080 2 1>
  <Line 0 8 -10 -16 #000080 2 1>
  <Line -10 8 20 0 #000080 2 1>
  <.PortSym 0 -30 1 0>
  <.PortSym 0 30 2 0>
</Symbol>
<Components>
  <SPICE X1 1 300 0 20 -26 0 0 "03_bridge_rectifier_D1.cir" 1 "_netp1,_netp2" 0 "yes" 0 "none" 0 "" 0>
  <Port P1 1 0 60 20 -26 0 0 "1" 1 "analog" 0>
  <Port P2 1 0 120 20 -26 0 0 "2" 1 "analog" 0>
</Components>
<Wires>
  <0 60 0 60 "p1" 10 30 0 "">
  <270 0 270 0 "p1" 280 -30 0 "">
  <0 120 0 120 "p2" 10 90 0 "">
  <330 0 330 0 "p2" 340 -30 0 "">
</Wires>
<Diagrams>
</Diagrams>
<Paintings>
</Paintings>
