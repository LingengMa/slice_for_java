背景介绍: 你需要帮我使用joern实现java项目切片.
数据准备:
input/repositories 包含所需的项目源代码.
input/data.json 包含代分析的切片条目.
  - 切片目标文件为 input/repositories/$project$/$file$, 其中 project, file 均为data.json中的字段.
  - 切片起点行号为 line 所标识.

环境配置:
我为你创建了一个空conda虚拟环境 slice_java, python=3.11, 请使用此环境开发和运行.

基础的项目骨架(空目录)已经搭建完毕, 所有必要文档(README除外)请放置于docs目录下.

请你先编写项目设计文档, 然后据此进行项目开发. 若有任何不确定的地方, 可以随时反问我.
